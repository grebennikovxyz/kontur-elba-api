"""Build the runtime request catalog from a locally downloaded official OpenAPI snapshot."""
import json
import sys
from pathlib import Path


def compile_requests(source):
    schemas = {}
    def request_node(node):
        if isinstance(node, list):
            return [request_node(value) for value in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[1]
            if name not in schemas:
                schemas[name] = request_node(source["components"]["schemas"][name])
        return {key: request_node(value) for key, value in node.items()
                if key not in ("example", "examples") and not key.startswith("x-")}
    paths = {}
    for path, methods in source["paths"].items():
        group = {}
        for method, op in methods.items():
            params = [{k: p[k] for k in ("name", "in", "required", "schema") if k in p}
                      for p in op["parameters"] if p["in"] in ("query", "path") and p["name"] != "version"]
            result = {"summary": op["summary"], "parameters": params}
            if "requestBody" in op:
                result["requestBody"] = {"content": {"application/json": {
                    "schema": request_node(op["requestBody"]["content"]["application/json"]["schema"])}}}
            group[method] = result
        paths[path] = group
    return {"paths": paths, "components": {"schemas": schemas}}


if __name__ == "__main__":
    input_file, output_file = map(Path, sys.argv[1:])
    contract = compile_requests(json.loads(input_file.read_bytes()))
    output_file.write_text(json.dumps(contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
