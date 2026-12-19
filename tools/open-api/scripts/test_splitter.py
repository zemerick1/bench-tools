#!/usr/bin/env python3
"""Fixture tests for the dependency-aware OpenAPI splitter."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from oasutil import dump_spec, normalize_servers, pointer_escape, redact_example_secrets
from spec_fetcher import (
    _is_cert_error,
    definition_for_category,
    merge_oas_fragments,
    oas_from_markdown,
    registry_entries,
    seed_local_sources,
    sidebar_endpoints,
    specs_from_ssr_props,
)
from spec_splitter import assign_group, build_slice, slice_output_path, split_spec
from spec_validate import validate_spec


def _base(**overrides) -> dict:
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "Fixture API", "version": "1.0.0"},
        "servers": [{"url": "https://example.test"}],
        "security": [{"BearerAuth": []}],
        "tags": [{"name": "Pets"}, {"name": "Stores"}],
        "paths": {},
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
                "UnusedAuth": {"type": "apiKey", "in": "header", "name": "X-Key"},
            },
            "schemas": {},
        },
    }
    spec.update(overrides)
    return spec


class OasUtilTests(unittest.TestCase):
    def test_pointer_roundtrip(self) -> None:
        name = "Foo/Bar~Baz"
        escaped = pointer_escape(name)
        self.assertEqual(escaped, "Foo~1Bar~0Baz")
        from oasutil import pointer_unescape

        self.assertEqual(pointer_unescape(escaped), name)

    def test_example_secrets_redacted(self) -> None:
        payload = {
            "twilio_sid": "AC" + "0" * 32,
            "oauth_cc_client_secret": {
                "examples": ["example-oauth-client-secret-value"]
            },
            "name": "keep-me",
        }
        redacted = redact_example_secrets(payload)
        self.assertEqual(redacted["twilio_sid"], "REDACTED")
        self.assertEqual(redacted["oauth_cc_client_secret"]["examples"], ["REDACTED"])
        self.assertEqual(redacted["name"], "keep-me")

    def test_redact_keeps_refs_and_scalar_placeholders(self) -> None:
        payload = {
            "token": {"$ref": "#/components/schemas/Token"},
            "apiToken": {
                "x-scalar-secret-token": "Token YOUR_API_TOKEN",
                "description": "API Token value format is Token {apitoken}",
            },
        }
        redacted = redact_example_secrets(payload)
        self.assertEqual(redacted["token"]["$ref"], "#/components/schemas/Token")
        self.assertEqual(redacted["apiToken"]["x-scalar-secret-token"], "Token YOUR_API_TOKEN")
        self.assertIn("Token {apitoken}", redacted["apiToken"]["description"])

    def test_switch_ip_server_normalized(self) -> None:
        servers = normalize_servers([{"url": "switch-ip/rest/v10.16"}])
        self.assertEqual(servers[0]["url"], "https://{switchIp}/rest/v10.16")
        self.assertEqual(servers[0]["variables"]["switchIp"]["default"], "192.0.2.1")

    def test_seed_local_sources_copies_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / "local"
            source = root / "source"
            dest = local / "mist" / "mist.json"
            dest.parent.mkdir(parents=True)
            dest.write_text('{"openapi":"3.1.0","paths":{}}', encoding="utf-8")
            self.assertEqual(seed_local_sources(source, local_dir=local), 1)
            self.assertEqual((source / "mist" / "mist.json").read_text(encoding="utf-8"), dest.read_text(encoding="utf-8"))


class SplitterFixtureTests(unittest.TestCase):
    def test_nested_refs_copied_unused_schema_dropped(self) -> None:
        spec = _base()
        spec["components"]["schemas"] = {
            "Leaf": {"type": "object", "properties": {"id": {"type": "string"}}},
            "Parent": {
                "type": "object",
                "properties": {"leaf": {"$ref": "#/components/schemas/Leaf"}},
            },
            "Unused": {"type": "string"},
        }
        spec["paths"] = {
            "/pets": {
                "get": {
                    "tags": ["Pets"],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Parent"}
                                }
                            },
                        }
                    },
                }
            }
        }
        results = split_spec(spec, api="fix", source_stem="core")
        self.assertEqual(len(results), 1)
        schemas = results[0].spec["components"]["schemas"]
        self.assertEqual(set(schemas), {"Parent", "Leaf"})
        self.assertEqual(schemas["Parent"]["properties"]["leaf"]["$ref"], "#/components/schemas/Leaf")
        self.assertNotIn("Unused", schemas)
        self.assertTrue(validate_spec(results[0].spec).ok)

    def test_circular_refs_preserved(self) -> None:
        spec = _base()
        spec["components"]["schemas"] = {
            "Node": {
                "type": "object",
                "properties": {
                    "child": {"$ref": "#/components/schemas/Node"},
                },
            }
        }
        spec["paths"] = {
            "/tree": {
                "get": {
                    "tags": ["Pets"],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Node"}
                                }
                            },
                        }
                    },
                }
            }
        }
        results = split_spec(spec, api="fix", source_stem="core")
        node = results[0].spec["components"]["schemas"]["Node"]
        self.assertEqual(node["properties"]["child"]["$ref"], "#/components/schemas/Node")
        self.assertTrue(validate_spec(results[0].spec).ok)
        self.assertEqual(results[0].unresolved, [])

    def test_allof_oneof(self) -> None:
        spec = _base()
        spec["components"]["schemas"] = {
            "A": {"type": "string"},
            "B": {"type": "integer"},
            "C": {"type": "boolean"},
            "Combo": {
                "allOf": [{"$ref": "#/components/schemas/A"}],
                "oneOf": [{"$ref": "#/components/schemas/B"}, {"$ref": "#/components/schemas/C"}],
            },
        }
        spec["paths"] = {
            "/combo": {
                "post": {
                    "tags": ["Pets"],
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Combo"}}
                        }
                    },
                    "responses": {"200": {"description": "ok"}},
                }
            }
        }
        schemas = split_spec(spec, api="fix", source_stem="core")[0].spec["components"]["schemas"]
        self.assertEqual(set(schemas), {"Combo", "A", "B", "C"})

    def test_path_level_parameter_ref(self) -> None:
        spec = _base()
        spec["components"]["parameters"] = {
            "PetId": {"name": "petId", "in": "path", "required": True, "schema": {"type": "string"}}
        }
        spec["paths"] = {
            "/pets/{petId}": {
                "parameters": [{"$ref": "#/components/parameters/PetId"}],
                "get": {
                    "tags": ["Pets"],
                    "responses": {"200": {"description": "ok"}},
                },
            }
        }
        slice_spec = split_spec(spec, api="fix", source_stem="core")[0].spec
        self.assertEqual(
            slice_spec["paths"]["/pets/{petId}"]["parameters"][0]["$ref"],
            "#/components/parameters/PetId",
        )
        self.assertIn("PetId", slice_spec["components"]["parameters"])

    def test_first_tag_wins_not_duplicated(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/both": {
                "get": {
                    "tags": ["Pets", "Stores"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/store": {
                "get": {
                    "tags": ["Stores"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
        }
        results = {item.group_id: item for item in split_spec(spec, api="fix", source_stem="core")}
        self.assertEqual(set(results), {"pets", "stores"})
        self.assertEqual(results["pets"].operation_count, 1)
        self.assertEqual(results["stores"].operation_count, 1)
        self.assertIn("/both", results["pets"].spec["paths"])
        self.assertNotIn("/both", results["stores"].spec["paths"])

    def test_untagged_goes_uncategorized(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/mystery": {"get": {"responses": {"200": {"description": "ok"}}}}
        }
        results = split_spec(spec, api="fix", source_stem="core")
        self.assertEqual([item.group_id for item in results], ["uncategorized"])

    def test_aoscx_internal_test_tables_are_omitted(self) -> None:
        spec = _base()
        spec["tags"] = [
            {"name": "Test_Dynamic_Ephemeral"},
            {"name": "Test_Table_One_Capability_Present"},
            {"name": "AAA_Test_Server"},
            {"name": "Diag_Test_Result"},
        ]
        spec["paths"] = {
            "/test/ephemeral": {
                "get": {
                    "tags": ["Test_Dynamic_Ephemeral"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/test/capability": {
                "get": {
                    "tags": ["Test_Table_One_Capability_Present", "AAA_Test_Server"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/aaa/test-server": {
                "get": {
                    "tags": ["AAA_Test_Server"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/diag/test-result": {
                "get": {
                    "tags": ["Diag_Test_Result"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
        }
        results = {item.group_id: item for item in split_spec(spec, api="aos-cx", source_stem="core")}
        self.assertEqual(set(results), {"aaa-test-server", "diag-test-result"})
        self.assertNotIn("uncategorized", results)
        self.assertEqual(results["aaa-test-server"].operation_count, 1)
        self.assertEqual(results["diag-test-result"].operation_count, 1)

    def test_non_aoscx_keeps_test_prefix_tags(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/test/ephemeral": {
                "get": {
                    "tags": ["Test_Dynamic_Ephemeral"],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        }
        results = split_spec(spec, api="fix", source_stem="core")
        self.assertEqual([item.group_id for item in results], ["test-dynamic-ephemeral"])

    def test_token_path_becomes_authentication(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/as/token.oauth2": {
                "post": {
                    "summary": "Generate Access Token",
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/login": {
                "post": {
                    "tags": ["Login"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/login-audit": {
                "get": {
                    "tags": ["LoginAudit"],
                    "responses": {"200": {"description": "ok"}},
                }
            },
        }
        results = {item.group_id: item for item in split_spec(spec, api="fix", source_stem="core")}
        self.assertEqual(set(results), {"authentication", "loginaudit"})
        self.assertEqual(results["authentication"].category, "Authentication")
        self.assertEqual(results["authentication"].operation_count, 2)
        self.assertEqual(
            results["authentication"].spec["paths"]["/as/token.oauth2"]["post"]["tags"],
            ["Authentication"],
        )
        self.assertNotIn("authentication", [assign_group("/pets", "get", {"tags": ["Pets"]}, {})[0]])

    def test_json_pointer_escaping(self) -> None:
        spec = _base()
        name = "Foo/Bar"
        spec["components"]["schemas"] = {
            name: {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        }
        spec["paths"] = {
            "/escaped": {
                "get": {
                    "tags": ["Pets"],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": f"#/components/schemas/{pointer_escape(name)}"
                                    }
                                }
                            },
                        }
                    },
                }
            }
        }
        slice_spec = split_spec(spec, api="fix", source_stem="core")[0].spec
        self.assertIn(name, slice_spec["components"]["schemas"])
        self.assertTrue(validate_spec(slice_spec).ok)

    def test_security_scheme_copied_unused_dropped(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/secure": {"get": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}}
        }
        schemes = split_spec(spec, api="fix", source_stem="core")[0].spec["components"]["securitySchemes"]
        self.assertEqual(set(schemes), {"BearerAuth"})

    def test_external_ref_is_unresolved(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/ext": {
                "get": {
                    "tags": ["Pets"],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "https://example.test/schema.json"}
                                }
                            },
                        }
                    },
                }
            }
        }
        result = split_spec(spec, api="fix", source_stem="core")[0]
        self.assertEqual(result.unresolved, ["https://example.test/schema.json"])
        self.assertFalse(validate_spec(result.spec).ok)

    def test_second_cut_by_ops_budget(self) -> None:
        spec = _base()
        spec["paths"] = {
            f"/network-monitoring/v1/clients/{i}": {
                "get": {"tags": ["Clients"], "responses": {"200": {"description": "ok"}}}
            }
            for i in range(5)
        } | {
            f"/network-monitoring/v1/devices/{i}": {
                "get": {"tags": ["Clients"], "responses": {"200": {"description": "ok"}}}
            }
            for i in range(5)
        }
        results = split_spec(spec, api="fix", source_stem="core", max_ops=4, max_bytes=10_000_000)
        self.assertGreater(len(results), 1)
        self.assertTrue(all(item.second_cut for item in results))
        self.assertTrue(all(item.operation_count <= 4 for item in results))
        self.assertEqual(sum(item.operation_count for item in results), 10)
        self.assertTrue(any("·" in item.group_title for item in results))

    def test_crud_on_one_path_stays_together(self) -> None:
        huge = {
            "type": "object",
            "description": "x" * 4000,
            "properties": {f"field{i}": {"type": "string"} for i in range(40)},
        }
        spec = _base()
        spec["components"]["schemas"] = {"Huge": huge}
        schema_ref = {"$ref": "#/components/schemas/Huge"}
        spec["paths"] = {
            "/network-config/v1alpha1/ethernet-interfaces": {
                "get": {
                    "tags": ["Interface Ethernet"],
                    "summary": "List Ethernet",
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {"schema": schema_ref}},
                        }
                    },
                }
            },
            "/network-config/v1alpha1/ethernet-interfaces/{name}": {
                "get": {
                    "tags": ["Interface Ethernet"],
                    "summary": "Get Ethernet",
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {"schema": schema_ref}},
                        }
                    },
                },
                "post": {
                    "tags": ["Interface Ethernet"],
                    "summary": "Create Ethernet",
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {"schema": schema_ref}},
                        }
                    },
                },
                "put": {
                    "tags": ["Interface Ethernet"],
                    "summary": "Replace Ethernet",
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {"schema": schema_ref}},
                        }
                    },
                },
                "patch": {
                    "tags": ["Interface Ethernet"],
                    "summary": "Update Ethernet",
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {"application/json": {"schema": schema_ref}},
                        }
                    },
                },
            },
        }
        results = split_spec(spec, api="fix", source_stem="core", max_ops=200, max_bytes=800)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].group_title, "Interface Ethernet")
        self.assertEqual(results[0].operation_count, 5)
        methods = {
            record["method"] for record in results[0].operation_records
        }
        self.assertEqual(methods, {"get", "post", "put", "patch"})

    def test_deterministic_dump(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/b": {"post": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}},
            "/a": {"get": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}},
        }
        first = split_spec(copy.deepcopy(spec), api="fix", source_stem="core")[0]
        second = split_spec(copy.deepcopy(spec), api="fix", source_stem="core")[0]
        self.assertEqual(dump_spec(first.spec), dump_spec(second.spec))
        dumped = dump_spec(first.spec)
        paths = json.loads(dumped)["paths"]
        self.assertEqual(list(paths), ["/a", "/b"])

    def test_output_path_includes_source_stem(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/x": {"get": {"tags": ["Access Points"], "responses": {"200": {"description": "ok"}}}}
        }
        monitoring = split_spec(
            spec, api="aruba-central", variant="mrt", source_stem="monitoring-81"
        )[0]
        troubleshooting = split_spec(
            spec, api="aruba-central", variant="mrt", source_stem="troubleshooting-85"
        )[0]
        root = Path("/tmp/openapi-docs")
        self.assertNotEqual(
            slice_output_path(root, monitoring),
            slice_output_path(root, troubleshooting),
        )
        self.assertTrue(
            str(slice_output_path(root, monitoring)).endswith(
                "specs/aruba-central/mrt/monitoring-81/access-points.json"
            )
        )

    def test_swagger2_definitions_copied(self) -> None:
        spec = {
            "swagger": "2.0",
            "info": {"title": "Axis", "version": "1.0"},
            "host": "admin-api.axissecurity.com",
            "schemes": ["https"],
            "paths": {
                "/api/v1.0/Tags": {
                    "get": {
                        "tags": ["ApplicationGroups"],
                        "responses": {
                            "200": {"schema": {"$ref": "#/definitions/ApplicationGroupModelV1"}}
                        },
                    }
                }
            },
            "definitions": {
                "ApplicationGroupModelV1": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                },
                "Unused": {"type": "string"},
            },
            "securityDefinitions": {
                "OAuthBearerToken": {"type": "apiKey", "name": "Authorization", "in": "header"}
            },
            "security": [{"OAuthBearerToken": []}],
        }
        result = split_spec(spec, api="axis", source_stem="axis")[0]
        slice_spec = result.spec
        self.assertEqual(slice_spec["swagger"], "2.0")
        self.assertNotIn("openapi", slice_spec)
        self.assertIn("ApplicationGroupModelV1", slice_spec["definitions"])
        self.assertNotIn("Unused", slice_spec["definitions"])
        self.assertEqual(
            slice_spec["servers"][0]["url"], "https://admin-api.axissecurity.com"
        )
        self.assertIn("OAuthBearerToken", slice_spec["securityDefinitions"])
        axis_scheme = slice_spec["securityDefinitions"]["OAuthBearerToken"]
        self.assertEqual(axis_scheme["type"], "apiKey")
        self.assertEqual(axis_scheme["name"], "Authorization")
        self.assertEqual(axis_scheme["x-scalar-secret-token"], "Bearer YOUR_JWT")
        self.assertEqual(result.unresolved, [])
        self.assertTrue(validate_spec(slice_spec).ok)

    def test_marketing_info_stripped(self) -> None:
        spec = _base()
        spec["info"] = {
            "title": "Mist API",
            "version": "2602.1.1",
            "contact": {"name": "Thomas Munzer", "email": "tmunzer@juniper.net"},
            "license": {"name": "MIT"},
            "description": (
                "> Version: **2602.1.1**\n"
                "<div class=\"notification\">NOTE</div>\n"
                "* [Mist Automation Guide](https://example.com)\n"
            ),
            "x-logo": {"url": "https://example.com/logo.png"},
        }
        spec["paths"] = {
            "/x": {"get": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}}
        }
        info = split_spec(spec, api="mist", source_stem="mist")[0].spec["info"]
        self.assertEqual(info["title"], "Pets")
        self.assertEqual(info["version"], "2602.1.1")
        self.assertNotIn("description", info)
        self.assertNotIn("contact", info)
        self.assertNotIn("license", info)
        self.assertNotIn("x-logo", info)

    def test_mist_token_scheme_rewritten(self) -> None:
        spec = _base()
        spec["security"] = [{"apiToken": []}]
        spec["components"]["securitySchemes"] = {
            "apiToken": {
                "type": "apiKey",
                "in": "header",
                "name": "Authorization",
                "description": "Format: API Token value format is `Token {apitoken}`",
            }
        }
        spec["paths"] = {
            "/x": {"get": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}}
        }
        slice_spec = split_spec(spec, api="mist", source_stem="mist")[0].spec
        scheme = slice_spec["components"]["securitySchemes"]["apiToken"]
        self.assertEqual(scheme["type"], "apiKey")
        self.assertEqual(scheme["name"], "Authorization")
        self.assertEqual(scheme["x-scalar-secret-token"], "Token YOUR_API_TOKEN")
        dumped = json.loads(dump_spec(slice_spec))
        self.assertEqual(
            dumped["components"]["securitySchemes"]["apiToken"]["x-scalar-secret-token"],
            "Token YOUR_API_TOKEN",
        )

    def test_uxi_injects_missing_http_bearer(self) -> None:
        spec = _base()
        spec.pop("security", None)
        spec["components"]["securitySchemes"] = {}
        spec["paths"] = {
            "/sensors": {
                "get": {
                    "tags": ["Pets"],
                    "security": [{"HTTPBearer": []}],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        }
        slice_spec = split_spec(spec, api="uxi", source_stem="uxi")[0].spec
        scheme = slice_spec["components"]["securitySchemes"]["HTTPBearer"]
        self.assertEqual(scheme["type"], "http")
        self.assertEqual(scheme["scheme"], "bearer")
        self.assertEqual(slice_spec["paths"]["/sensors"]["get"]["security"], [{"HTTPBearer": []}])

    def test_clearpass_strips_empty_op_security(self) -> None:
        spec = _base()
        spec.pop("security", None)
        spec["components"]["securitySchemes"] = {}
        spec["paths"] = {
            "/oauth": {
                "post": {
                    "tags": ["Pets"],
                    "security": [],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/api-client": {
                "get": {
                    "tags": ["Pets"],
                    "security": [],
                    "responses": {"200": {"description": "ok"}},
                }
            },
        }
        results = {item.group_id: item.spec for item in split_spec(spec, api="clearpass", source_stem="api")}
        oauth = results["authentication"]
        client = results["pets"]
        self.assertEqual(
            oauth["components"]["securitySchemes"]["BearerAuth"]["scheme"],
            "bearer",
        )
        self.assertEqual(oauth["security"], [{"BearerAuth": []}])
        self.assertEqual(oauth["paths"]["/oauth"]["post"]["security"], [])
        self.assertNotIn("security", client["paths"]["/api-client"]["get"])

    def test_dangling_security_dropped(self) -> None:
        spec = _base()
        spec["security"] = [{"AccessToken": []}]
        spec["components"]["securitySchemes"] = {
            "OAuth2": {"type": "oauth2", "flows": {"clientCredentials": {"tokenUrl": "https://sso.example", "scopes": {}}}}
        }
        spec["paths"] = {
            "/x": {
                "get": {
                    "tags": ["Pets"],
                    "security": [{"OAuth2": []}],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        }
        slice_spec = split_spec(spec, api="aruba-central", source_stem="cfg")[0].spec
        self.assertEqual(slice_spec["security"], [{"OAuth2": []}])
        self.assertIn("OAuth2", slice_spec["components"]["securitySchemes"])
        self.assertNotIn("AccessToken", slice_spec["components"]["securitySchemes"])

    def test_servers_and_info_copied(self) -> None:
        spec = _base()
        spec["paths"] = {
            "/x": {"get": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}}
        }
        slice_spec = split_spec(spec, api="fix", source_stem="core")[0].spec
        self.assertEqual(slice_spec["servers"], spec["servers"])
        self.assertEqual(slice_spec["info"]["title"], "Pets")

    def test_multi_tag_slice_uses_tag_description(self) -> None:
        spec = _base()
        spec["info"]["description"] = (
            "API to retrieve VSX (Virtual Switching Extension) information for switches."
        )
        spec["tags"] = [
            {"name": "Clients", "description": "APIs for managing network clients."},
            {
                "name": "Client Onboarding",
                "description": "APIs to retrieve onboarding stage scores and top reasons.",
            },
            {"name": "Switch", "description": "Switch Monitoring APIs to get details about Switch and related info"},
        ]
        spec["paths"] = {
            "/network-monitoring/v1/clients": {
                "get": {"tags": ["Clients"], "responses": {"200": {"description": "ok"}}}
            },
            "/network-monitoring/v1/client-onboarding": {
                "get": {"tags": ["Client Onboarding"], "responses": {"200": {"description": "ok"}}}
            },
            "/network-monitoring/v1/switches/{serial}/vsx": {
                "get": {"tags": ["Switch"], "responses": {"200": {"description": "vsx"}}}
            },
        }
        results = {
            item.group_id: item.spec
            for item in split_spec(spec, api="aruba-central", source_stem="monitoring-81")
        }
        self.assertEqual(results["clients"]["info"]["description"], "APIs for managing network clients.")
        self.assertEqual(
            results["client-onboarding"]["info"]["description"],
            "APIs to retrieve onboarding stage scores and top reasons.",
        )
        self.assertEqual(
            results["switch"]["info"]["description"],
            "Switch Monitoring APIs to get details about Switch and related info",
        )
        self.assertNotIn("VSX", results["clients"]["info"]["description"])
        self.assertEqual(
            results["clients"]["tags"][0]["description"],
            "APIs for managing network clients.",
        )

    def test_single_feature_keeps_document_description(self) -> None:
        spec = _base()
        spec["info"]["description"] = "The Reporting APIs for managing network reports."
        spec["tags"] = [{"name": "Pets", "description": "A shorter tag blurb."}]
        spec["paths"] = {
            "/x": {"get": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}}
        }
        info = split_spec(spec, api="fix", source_stem="reporting")[0].spec["info"]
        self.assertEqual(info["description"], "The Reporting APIs for managing network reports.")

    def test_html_tag_description_does_not_replace_document_blurb(self) -> None:
        spec = _base()
        spec["info"]["description"] = "Plain document description."
        spec["tags"] = [
            {"name": "Pets", "description": "See https://example.com/pets"},
            {"name": "Stores", "description": "Store APIs."},
        ]
        spec["paths"] = {
            "/pets": {"get": {"tags": ["Pets"], "responses": {"200": {"description": "ok"}}}},
            "/stores": {"get": {"tags": ["Stores"], "responses": {"200": {"description": "ok"}}}},
        }
        results = {item.group_id: item.spec for item in split_spec(spec, api="fix", source_stem="core")}
        self.assertEqual(results["pets"]["info"]["description"], "Plain document description.")
        self.assertEqual(results["stores"]["info"]["description"], "Store APIs.")

    def test_build_slice_keeps_refs(self) -> None:
        spec = _base()
        spec["components"]["schemas"] = {"A": {"type": "string"}}
        spec["paths"] = {
            "/x": {
                "get": {
                    "tags": ["Pets"],
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {"schema": {"$ref": "#/components/schemas/A"}}
                            },
                        }
                    },
                }
            }
        }
        from spec_splitter import Operation, assign_group

        grouping = {"maps": []}
        path, method, operation, path_item = next(
            ((p, m, o, i) for p, m, o, i in __import__("oasutil").iter_operations(spec))
        )
        group_id, title, category, tags = assign_group(path, method, operation, grouping)
        op = Operation(path, method, operation, path_item, tags, group_id, title, category)
        document, unresolved = build_slice(spec, [op], title_suffix=title)
        self.assertEqual(unresolved, [])
        self.assertEqual(
            document["paths"]["/x"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/A",
        )


class ValidatorTests(unittest.TestCase):
    def test_empty_paths_fail(self) -> None:
        result = validate_spec({"openapi": "3.1.0", "info": {"title": "x", "version": "1"}, "paths": {}})
        self.assertFalse(result.ok)

    def test_missing_ref_fails(self) -> None:
        spec = {
            "openapi": "3.1.0",
            "info": {"title": "x", "version": "1"},
            "paths": {
                "/x": {
                    "get": {
                        "responses": {
                            "200": {
                                "description": "ok",
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/Missing"}
                                    }
                                },
                            }
                        }
                    }
                }
            },
        }
        result = validate_spec(spec)
        self.assertFalse(result.ok)
        self.assertTrue(any("unresolved" in error for error in result.errors))


class SpecDiscoveryTests(unittest.TestCase):
    def test_wrapped_certificate_verify_failed_message(self) -> None:
        outer = ConnectionError("connect")
        outer.__cause__ = RuntimeError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get issuer certificate"
        )
        self.assertTrue(_is_cert_error(outer))
        self.assertFalse(_is_cert_error(TimeoutError("timed out")))
    def test_legacy_stable_registry_skips_history_and_non_openapi(self) -> None:
        props = {
            "apiDefinitions": [
                {"filename": "authorization.json", "type": "openapi"},
                {"filename": "notes.md", "type": "basic"},
            ],
            "context": {
                "project": {
                    "stable": {
                        "apiRegistries": [
                            {"filename": "authorization.json", "uuid": "abc"},
                            {"filename": "monitoring-1.json", "uuid": "old"},
                        ]
                    }
                }
            },
        }
        self.assertEqual(
            specs_from_ssr_props(props),
            [{"filename": "authorization.json", "uuid": "abc"}],
        )

    def test_rendered_version_registry_when_stable_has_no_rows(self) -> None:
        props = {
            "apiDefinitions": [
                {"filename": "monitoring-81.json", "type": "openapi"},
                {"filename": "network-monitoring-final-openapi.json", "type": "openapi"},
            ],
            "version": {
                "is_stable": True,
                "apiRegistries": [
                    {"filename": "monitoring.json", "uuid": "old"},
                    {"filename": "monitoring-81.json", "uuid": "new"},
                ],
            },
            "context": {"project": {"stable": {"version": "6a7aae71eb3f06e5c048ed84"}}},
        }
        self.assertEqual(len(registry_entries(props)), 2)
        with self.assertLogs("spec_fetcher", level="WARNING") as logs:
            specs = specs_from_ssr_props(props)
        self.assertEqual(specs, [{"filename": "monitoring-81.json", "uuid": "new"}])
        self.assertTrue(any("network-monitoring-final-openapi.json" in line for line in logs.output))

    def test_definition_uuid_used_when_registry_has_no_row(self) -> None:
        props = {
            "apiDefinitions": [
                {"filename": "extra.json", "type": "openapi", "uuid": "from-def"},
            ],
            "version": {"apiRegistries": []},
            "context": {"project": {"stable": {"version": "only-an-id"}}},
        }
        self.assertEqual(
            specs_from_ssr_props(props),
            [{"filename": "extra.json", "uuid": "from-def"}],
        )

    def test_swagger_type_joins_to_the_registry(self) -> None:
        props = {
            "apiDefinitions": [
                {"filename": "api-operations.json", "type": "swagger"},
                {"filename": "notes.md", "type": "basic"},
            ],
            "version": {
                "apiRegistries": [
                    {"filename": "api-operations.json", "uuid": "cppm-uuid"},
                ]
            },
        }
        self.assertEqual(
            specs_from_ssr_props(props),
            [{"filename": "api-operations.json", "uuid": "cppm-uuid"}],
        )

    def test_rendered_version_wins_over_an_older_stable_list(self) -> None:
        props = {
            "apiDefinitions": [{"filename": "a.json", "type": "openapi"}],
            "version": {"apiRegistries": [{"filename": "a.json", "uuid": "from-version"}]},
            "context": {
                "project": {
                    "stable": {"apiRegistries": [{"filename": "a.json", "uuid": "from-stable"}]}
                }
            },
        }
        self.assertEqual(specs_from_ssr_props(props)[0]["uuid"], "from-version")


class MarkdownRebuildTests(unittest.TestCase):
    def test_sidebar_endpoints_decode_category(self) -> None:
        props = {
            "sidebar": [
                {
                    "title": "Monitoring",
                    "pages": [
                        {
                            "type": "basic",
                            "title": "Devices",
                            "slug": "devices",
                            "category": "/branches/26.10/categories/reference/Monitoring",
                            "pages": [
                                {
                                    "type": "endpoint",
                                    "slug": "list-devices",
                                    "title": "List Devices",
                                    "category": "/branches/26.10/categories/reference/Monitoring",
                                }
                            ],
                        }
                    ],
                },
                {
                    "type": "endpoint",
                    "slug": "list-roles",
                    "category": "/branches/26.10/categories/reference/Roles%20%26%20Policy",
                },
            ]
        }
        self.assertEqual(
            sidebar_endpoints(props),
            [
                {"slug": "list-devices", "category": "Monitoring"},
                {"slug": "list-roles", "category": "Roles & Policy"},
            ],
        )

    def test_category_maps_exact_suffix_single_and_unmapped(self) -> None:
        filenames = ["roles-policy.json", "monitoring-81.json", "vlans-networks.json"]
        self.assertEqual(definition_for_category("Roles & Policy", filenames), "roles-policy.json")
        self.assertEqual(definition_for_category("VLANs & Networks", filenames), "vlans-networks.json")
        self.assertEqual(definition_for_category("Monitoring", filenames), "monitoring-81.json")
        self.assertEqual(
            definition_for_category("HPE Networking UXI Configuration", ["hpe-networking-uxi-configuration-1.json"]),
            "hpe-networking-uxi-configuration-1.json",
        )
        self.assertIsNone(definition_for_category("Nope", filenames))
        self.assertIsNone(
            definition_for_category("Monitoring", ["monitoring-81.json", "monitoring-82.json"])
        )

    def test_merge_fragments_unions_paths_components_and_tags(self) -> None:
        first = {
            "openapi": "3.0.0",
            "info": {"title": "Monitoring", "version": "1"},
            "servers": [{"url": "https://example.test"}],
            "security": [{"bearer": []}],
            "tags": [{"name": "Devices", "description": "device calls"}],
            "paths": {
                "/devices": {
                    "get": {"operationId": "listDevices", "responses": {"200": {"description": "ok"}}},
                    "parameters": [{"name": "limit", "in": "query"}],
                }
            },
            "components": {"schemas": {"Device": {"type": "object"}}},
        }
        second = {
            "openapi": "3.0.0",
            "info": {"title": "Other", "version": "9"},
            "tags": [{"name": "Devices", "description": "ignored"}, {"name": "Sites"}],
            "paths": {
                "/devices": {"post": {"operationId": "createDevice"}},
                "/sites": {"get": {"operationId": "listSites"}},
            },
            "components": {
                "schemas": {"Device": {"type": "object"}, "Site": {"type": "object"}},
                "parameters": {"SiteId": {"name": "siteId", "in": "path"}},
            },
        }
        conflict = {
            "paths": {"/devices": {"get": {"operationId": "listDevicesV2"}}},
            "components": {"schemas": {"Device": {"type": "string"}}},
        }
        with self.assertLogs("spec_fetcher", level="WARNING") as logs:
            merged = merge_oas_fragments([first, second, conflict])
        self.assertEqual(merged["info"]["title"], "Monitoring")
        self.assertEqual(merged["servers"], [{"url": "https://example.test"}])
        self.assertEqual(merged["security"], [{"bearer": []}])
        self.assertEqual(set(merged["paths"]), {"/devices", "/sites"})
        self.assertEqual(merged["paths"]["/devices"]["get"]["operationId"], "listDevices")
        self.assertEqual(merged["paths"]["/devices"]["post"]["operationId"], "createDevice")
        self.assertEqual(merged["paths"]["/devices"]["parameters"][0]["name"], "limit")
        self.assertEqual(set(merged["components"]["schemas"]), {"Device", "Site"})
        self.assertEqual(merged["components"]["schemas"]["Device"], {"type": "object"})
        self.assertIn("SiteId", merged["components"]["parameters"])
        self.assertEqual([tag["name"] for tag in merged["tags"]], ["Devices", "Sites"])
        self.assertTrue(any("GET /devices" in line for line in logs.output))
        self.assertTrue(any("components.schemas.Device" in line for line in logs.output))

    def test_oas_block_from_markdown(self) -> None:
        oas = {
            "openapi": "3.0.0",
            "info": {"title": "T", "version": "1"},
            "paths": {"/x": {"get": {"responses": {"200": {"description": "ok"}}}}},
        }
        text = "intro\n\n```json\n" + '{"note": true}' + "\n```\n\n```json\n" + json.dumps(oas) + "\n```\n"
        self.assertEqual(oas_from_markdown(text), oas)
        self.assertIsNone(oas_from_markdown("no fence here"))
        self.assertIsNone(oas_from_markdown('```json\n{"openapi": "3.0.0"}\n```'))


if __name__ == "__main__":
    unittest.main()
