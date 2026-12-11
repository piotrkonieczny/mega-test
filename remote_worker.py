#!/usr/bin/env python3
"""Remote-only incident-lookup worker. No CLI URL argument; no plaintext logs."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import traceback
import urllib.error
import urllib.parse
import urllib.request

FIELDS = ["date", "time", "clock", "line", "cause"]
SKILL_VERSION = "1"
ITERATIONS = 600_000
FORMAT = "s02e04-private-result-v1"


class Stop(Exception):
    """An unsupported or ambiguous server response; never print its details."""


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def normalized(value):
    return re.sub(r"[^a-z0-9]", "", value.lower())


def objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def unique(values, what):
    distinct = {encode(value): value for value in values}
    if len(distinct) != 1:
        raise Stop("Ambiguous or absent " + what)
    return next(iter(distinct.values()))


def payload(result):
    if result.get("isError"):
        raise Stop("Tool returned isError")
    candidates = []
    if "structuredContent" in result:
        candidates.append(result["structuredContent"])
    for item in result.get("content", []):
        if item.get("type") == "text":
            try:
                candidates.append(json.loads(item["text"]))
            except (ValueError, KeyError):
                # Unstructured prose is not a reliable source of IDs or tokens.
                pass
    if not candidates:
        raise Stop("No structured tool response")
    # structuredContent is canonical when both forms are supplied by MCP.
    return candidates[0]


def step_token(data):
    return unique(
        [value for obj in objects(data) for key, value in obj.items()
         if normalized(key) in {"step", "steptoken", "nextsteptoken"}
         and isinstance(value, str) and value],
        "step token",
    )


def validate(value, schema, root=None):
    """Conservative input-schema subset: unsupported constraints stop the run."""
    root = schema if root is None else root
    if not isinstance(schema, dict):
        raise Stop("Unsupported JSON schema")
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/") or set(schema) - {"$ref", "description", "title"}:
            raise Stop("Unsupported reference")
        target = root
        for segment in ref[2:].split("/"):
            target = target[segment.replace("~1", "/").replace("~0", "~")]
        return validate(value, target, root)
    supported = {
        "type", "properties", "required", "additionalProperties", "items", "enum",
        "const", "description", "title", "default", "$schema", "$defs", "definitions",
        "minLength", "maxLength", "pattern", "minItems", "maxItems", "uniqueItems",
        "anyOf", "oneOf", "allOf", "examples", "deprecated",
    }
    if set(schema) - supported:
        raise Stop("Unsupported JSON schema constraint")
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword in schema:
            count = 0
            for branch in schema[keyword]:
                try:
                    validate(value, branch, root)
                    count += 1
                except Stop:
                    pass
            expected = len(schema[keyword]) if keyword == "allOf" else 1
            if count < expected or (keyword == "oneOf" and count != 1):
                raise Stop("Schema alternatives rejected argument")
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    checks = {"object": isinstance(value, dict), "array": isinstance(value, list),
              "string": isinstance(value, str), "null": value is None,
              "boolean": isinstance(value, bool),
              "integer": type(value) is int, "number": type(value) in (int, float)}
    if types and not any(checks.get(t, False) for t in types):
        raise Stop("Schema type mismatch")
    if "const" in schema and value != schema["const"]:
        raise Stop("Schema const mismatch")
    if "enum" in schema and value not in schema["enum"]:
        raise Stop("Schema enum mismatch")
    if isinstance(value, dict):
        if not set(schema.get("required", [])).issubset(value):
            raise Stop("Missing required argument")
        for key, item in value.items():
            if key in schema.get("properties", {}):
                validate(item, schema["properties"][key], root)
            else:
                extra = schema.get("additionalProperties", True)
                if extra is False:
                    raise Stop("Extra argument")
                if isinstance(extra, dict):
                    validate(item, extra, root)
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", float("inf")):
            raise Stop("Array length")
        if schema.get("uniqueItems") and len({encode(x) for x in value}) != len(value):
            raise Stop("Duplicate array item")
        for item in value:
            validate(item, schema.get("items", {}), root)
    elif isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", float("inf")):
            raise Stop("String length")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise Stop("String pattern")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Stop("Redirect refused")


class MCP:
    def __init__(self, url, journal):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.fragment or parsed.username:
            raise Stop("Invalid secret endpoint")
        self.url, self.journal = url, journal
        self.session = None
        self.protocol = "2025-03-26"
        self.counter = 0
        self.opener = urllib.request.build_opener(NoRedirect())

    def rpc(self, method, params=None, notification=False):
        self.counter += 1
        request = {"jsonrpc": "2.0", "method": method}
        if not notification:
            request["id"] = self.counter
        if params is not None:
            request["params"] = params
        raw = encode(request)
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": self.protocol}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        event = {"url": self.url, "method": "POST", "headers": headers,
                 "request_b64": base64.b64encode(raw).decode()}
        self.journal.append(event)
        req = urllib.request.Request(self.url, data=raw, headers=headers, method="POST")
        try:
            response = self.opener.open(req, timeout=45)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            event.update(status=response.status, response_headers=list(response.headers.items()),
                         response_b64=base64.b64encode(body).decode())
            if not 200 <= response.status < 300:
                raise Stop("HTTP failure")
            if response.headers.get("Mcp-Session-Id"):
                self.session = response.headers["Mcp-Session-Id"]
            if notification:
                return None
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                replies = []
                for block in re.split(r"\r?\n\r?\n", body.decode()):
                    data = "\n".join(line[5:].lstrip(" ") for line in block.splitlines()
                                     if line.startswith("data:"))
                    if data:
                        replies.append(json.loads(data))
                reply = unique([r for r in replies if r.get("id") == request["id"]], "RPC reply")
            else:
                reply = json.loads(body)
        if reply.get("id") != request["id"] or reply.get("jsonrpc") != "2.0":
            raise Stop("Invalid RPC response")
        if "error" in reply:
            raise Stop("RPC error")
        return reply["result"]

    def discover(self):
        result = self.rpc("initialize", {
            "protocolVersion": self.protocol, "capabilities": {},
            "clientInfo": {"name": "remote-incident-lookup", "version": "1"},
        })
        self.protocol = result["protocolVersion"]
        if self.protocol not in {"2024-11-05", "2025-03-26", "2025-06-18"}:
            raise Stop("Unsupported MCP protocol version")
        self.rpc("notifications/initialized", notification=True)
        # Discover resource metadata only if advertised. Do not read resource bodies.
        if "resources" in result.get("capabilities", {}):
            self.rpc("resources/list")
        tools, cursor = [], None
        for _ in range(10):
            page = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(page["tools"])
            cursor = page.get("nextCursor")
            if not cursor:
                break
        else:
            raise Stop("Too many tool pages")
        return tools


class Worker:
    def __init__(self, client, tools):
        self.client = client
        self.tools = {}
        for name in ("search", "read", "redact", "submit"):
            self.tools[name] = unique([t for t in tools if t["name"] == name], name + " tool")

    def call(self, name, roles, token=None, record=None):
        tool = self.tools[name]
        schema = tool["inputSchema"]
        # Object schemas only. Do not guess through arbitrary schema alternatives.
        if schema.get("type") != "object" or "properties" not in schema:
            raise Stop("Unsupported tool input shape")
        args = {}
        seen = set()
        for key in schema["properties"]:
            role = normalized(key)
            if role in {"step", "steptoken", "token"} and token is not None:
                args[key] = token
                seen.add("token")
            elif name == "submit" and role == "result" and "text" in roles:
                args[key] = roles["text"]
                seen.add("text")
            elif role in roles:
                args[key] = roles[role]
                seen.add(role)
            elif record is not None and role in {"id", "recordid", "entryid", "incidentid", "ref"}:
                # Use only an identifier actually present under the same schema key.
                matches = [v for k, v in record.items() if normalized(k) == role]
                if matches:
                    args[key] = unique(matches, "record identifier")
                    seen.add("identifier")
        required_roles = set(roles) - {"query"}
        if not required_roles.issubset(seen) or (token is not None and "token" not in seen):
            raise Stop("Required skill argument absent from discovered schema")
        if record is not None and "identifier" not in seen:
            raise Stop("No unambiguous record identifier")
        validate(args, schema)
        return payload(self.client.rpc("tools/call", {"name": tool["name"], "arguments": args}))

    def run(self):
        search = self.call("search", {"scope": "ops/live", "query": "tram-3"})
        # Only inspect entries in arrays. Require a literal tram-3 value or label;
        # do not accidentally select the outer results object or a substring tram-30.
        arrays = []
        for obj in objects(search):
            arrays.extend(v for v in obj.values() if isinstance(v, list))
        if isinstance(search, list):
            arrays.append(search)
        matches = []
        for array in arrays:
            for entry in array:
                if isinstance(entry, dict) and any(
                    isinstance(v, str) and re.search(r"(?<![\w-])tram-3(?![\w-])", v)
                    for v in entry.values()
                ):
                    matches.append(entry)
        record = unique(matches, "tram-3 entry")
        read = self.call("read", {"fields": FIELDS}, step_token(search), record)
        fields = unique([o for o in objects(read) if all(f in o for f in FIELDS)], "record fields")
        # No normalization of the date, time, clock, or cause. Names in cause are
        # handled by the job's redactor, never by a local heuristic.
        if not all(isinstance(fields[f], str) and "\n" not in fields[f] and "\r" not in fields[f]
                   for f in FIELDS):
            raise Stop("Record field cannot be represented as a single unchanged line")
        text = "\n".join(f + ": " + fields[f] for f in FIELDS)
        redacted = self.call("redact", {"text": text}, step_token(read))
        clean = unique([o["text"] for o in objects(redacted)
                        if isinstance(o.get("text"), str)], "redacted text")
        result = self.call("submit", {"text": clean, "skillversion": SKILL_VERSION}, step_token(redacted))
        return {"submission_response": result}


def encrypt_result(document, password):
    if len(password) < 32 or "\n" in password or "\r" in password:
        raise Stop("Result key must contain at least 32 characters and no newline")
    env = {**os.environ, "S02E04_OPENSSL_PASSWORD": password}
    encrypted = subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-md", "sha256", "-iter", str(ITERATIONS),
         "-pass", "env:S02E04_OPENSSL_PASSWORD"],
        input=encode(document), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=True,
    ).stdout
    salt = secrets.token_bytes(32)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS, 32)
    unsigned = {"format": FORMAT, "iterations": ITERATIONS,
                "auth_salt": base64.b64encode(salt).decode(),
                "ciphertext": base64.b64encode(encrypted).decode()}
    unsigned["mac"] = hmac.new(key, encode(unsigned), hashlib.sha256).hexdigest()
    return encode(unsigned)


def main():
    # Refuse accidental local execution even when a bearer URL is present.
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_OS") != "Linux":
        print("Remote worker requires GitHub Actions.")
        return 1
    journal = []
    document = {"format": FORMAT, "transcript": journal, "status": "stopped",
                "github": {key: os.environ.get(key) for key in (
                    "GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT",
                    "GITHUB_WORKFLOW_REF", "RUNNER_OS", "RUNNER_ENVIRONMENT",
                )}}
    password = os.environ.pop("S02E04_RESULT_KEY", "")
    # Verify encryption works before issuing ANY job request.
    try:
        encrypt_result({"preflight": True}, password)
    except BaseException:
        print("Private transport preflight failed; no job request was made.")
        return 1
    try:
        url = os.environ.pop("S02E04_JOB1_URL")
        client = MCP(url, journal)
        document["result"] = Worker(client, client.discover()).run()
        document["status"] = "submitted"
    except BaseException:
        document["private_failure"] = traceback.format_exc()
    try:
        output = Path("private-result.enc.json")
        encrypted = encrypt_result(document, password)
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
    except BaseException:
        print("Private result transport failed; inspect configuration before retrying.")
        return 1
    print("Private run complete; encrypted diagnostic bundle prepared.")
    # This means submission was attempted successfully, not that the course accepted it.
    return 0 if document["status"] == "submitted" else 1


if __name__ == "__main__":
    # Never let an exception or a KeyboardInterrupt print private context.
    try:
        exit_code = main()
    except BaseException:
        exit_code = 1
    sys.exit(exit_code)
