"""One source for portable plugin skills and their on-demand MCP resources."""
from hashlib import sha256
from pathlib import Path

from mcp import types
from mcp.shared.exceptions import MCPError

SKILLS = "io.modelcontextprotocol/skills"
URI = "skill://elba-documents/SKILL.md"
SKILL = Path(__file__).parent / "skills" / "elba-documents" / "SKILL.md"


def entry():
    raw = SKILL.read_bytes()
    header = raw.decode("utf-8").split("---", 2)[1]
    metadata = dict(line.split(": ", 1) for line in header.splitlines() if line)
    return {"uri": URI, "frontmatter": metadata, "resources": [
        {"uri": URI, "digest": "sha256:" + sha256(raw).hexdigest(), "size": len(raw)}]}


def check_uri(uri):
    if str(uri) != URI:
        raise MCPError(-32602, "Неизвестный ресурс навыка.")


async def list_skills(ctx, params):
    if params.cursor:
        raise MCPError(-32602, "Неизвестная страница.")
    return {"resultType":"complete", "skills":[entry()], "ttlMs":60000, "cacheScope":"public"}


async def get_skill(ctx, params):
    check_uri(params.uri)
    return {"resultType":"complete", "skill":entry(), "ttlMs":60000, "cacheScope":"public"}


async def resources(ctx, params):
    return types.ListResourcesResult(resources=[types.Resource(uri=URI, name="elba-documents", mime_type="text/markdown")])


async def read(ctx, params):
    check_uri(params.uri)
    return types.ReadResourceResult(contents=[types.TextResourceContents(
        uri=URI, mime_type="text/markdown", text=SKILL.read_bytes().decode("utf-8"))])


def register(server):
    server.extensions[SKILLS] = {}
    server.add_request_handler("skills/list", types.PaginatedRequestParams, list_skills)
    server.add_request_handler("skills/get", types.ReadResourceRequestParams, get_skill)
