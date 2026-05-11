import json
import sys
import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

from mcp_client import MCPClient

HOST = "localhost"
PORT = 8080


class MCPProxyHandler(BaseHTTPRequestHandler):
    def _send_json(self, data, status=200):
        body = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.strip("/")
        query = parsed.query

        print(f"DEBUG: Received GET request to path: '{parsed.path}' -> stripped: '{path}'")

        # Try to read JSON body from GET request (unconventional but supported)
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length else ""
        
        jsonrpc_request = {}
        if body:
            try:
                jsonrpc_request = json.loads(body)
                print(f"DEBUG: Parsed JSON-RPC request from GET body: {jsonrpc_request}")
            except json.JSONDecodeError as e:
                print(f"DEBUG: JSON decode error in GET: {e}")

        # For GET requests, try to get tool name from params.name first
        tool_name = None
        params = jsonrpc_request.get("params", {})
        if isinstance(params, dict) and params.get("name"):
            tool_name = params.get("name")
            print(f"DEBUG: Got tool_name from params.name: '{tool_name}'")
        
        # If no tool name in params, use path as fallback
        if not tool_name:
            if path == "tools":
                tool_name = "tools"
            elif path:
                path_segments = path.split("/")
                tool_name = path_segments[-1]
            print(f"DEBUG: Got tool_name from path: '{tool_name}'")

        if tool_name == "tools":
            print("DEBUG: Handling /tools request")
            try:
                tools = asyncio.run(self._list_tools())
                response = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.inputSchema,
                    }
                    for tool in tools
                ]
                self._send_json(response)
            except Exception as exc:
                print(f"DEBUG: Error listing tools: {exc}")
                self._send_json({"error": str(exc)}, status=500)
        elif tool_name == "prompts":
            print("DEBUG: Handling /prompts request")
            try:
                prompts = asyncio.run(self._list_prompts())
                response = []
                for prompt in prompts:
                    arguments = []
                    if getattr(prompt, "arguments", None):
                        arguments = [arg.name for arg in prompt.arguments or []]
                    response.append({
                        "name": prompt.name,
                        "description": prompt.description,
                        "arguments": arguments,
                    })
                self._send_json(response)
            except Exception as exc:
                print(f"DEBUG: Error listing prompts: {exc}")
                self._send_json({"error": str(exc)}, status=500)
        elif tool_name == "resources":
            print("DEBUG: Handling /resources request")
            try:
                uri = None
                if query:
                    from urllib.parse import parse_qs
                    parsed_qs = parse_qs(query)
                    uri = parsed_qs.get("uri", [None])[0]
                if uri:
                    resource = asyncio.run(self._read_resource(uri))
                    self._send_json({"uri": uri, "content": resource})
                else:
                    resources = asyncio.run(self._list_resources())
                    self._send_json(resources)
            except Exception as exc:
                print(f"DEBUG: Error listing resources: {exc}")
                self._send_json({"error": str(exc)}, status=500)
        elif tool_name == "prompt":
            print("DEBUG: Handling /prompt request")
            try:
                prompt_name = None
                if query:
                    from urllib.parse import parse_qs
                    parsed_qs = parse_qs(query)
                    prompt_name = parsed_qs.get("name", [None])[0]
                    prompt_args = {k: v[0] if len(v) == 1 else v for k, v in parsed_qs.items() if k != "name"}
                else:
                    prompt_name = params.get("name") if isinstance(params, dict) else None
                    prompt_args = params.get("arguments", {}) if isinstance(params, dict) else {}

                if not prompt_name:
                    raise ValueError("Missing prompt name")

                prompt_messages = asyncio.run(self._get_prompt(prompt_name, prompt_args))
                self._send_json({"name": prompt_name, "messages": prompt_messages})
            except Exception as exc:
                print(f"DEBUG: Error getting prompt: {exc}")
                self._send_json({"error": str(exc)}, status=500)
        elif tool_name:
            # Tool call with parameters from query string or JSON body
            tool_input = {}
            
            # Get arguments from JSON body if present
            if jsonrpc_request:
                arguments = params.get("arguments", {})
                if isinstance(arguments, dict):
                    tool_input.update(arguments)
            
            # Also parse query params as fallback
            if query and not tool_input:
                from urllib.parse import parse_qs
                parsed_qs = parse_qs(query)
                for key, values in parsed_qs.items():
                    tool_input[key] = values[0] if len(values) == 1 else values

            print(f"DEBUG: GET tool call - tool_name: '{tool_name}', tool_input: {tool_input}")

            try:
                result = asyncio.run(self._call_tool(tool_name, tool_input))
                print(f"DEBUG: GET tool call successful")
                
                # If this was a JSON-RPC request, format response accordingly
                if jsonrpc_request:
                    request_id = jsonrpc_request.get("id")
                    response = {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": result
                    }
                    self._send_json(response)
                else:
                    self._send_json(result)
            except Exception as exc:
                print(f"DEBUG: GET tool call failed: {exc}")
                if jsonrpc_request:
                    request_id = jsonrpc_request.get("id")
                    response = {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32603,
                            "message": str(exc)
                        }
                    }
                    self._send_json(response, status=500)
                else:
                    self._send_json({"error": str(exc)}, status=500)
        else:
            print("DEBUG: Empty path in GET, returning 404")
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        print(f"DEBUG: Raw self.path: '{self.path}'")
        parsed = urlparse(self.path)
        print(f"DEBUG: urlparse result - scheme: '{parsed.scheme}', netloc: '{parsed.netloc}', path: '{parsed.path}', query: '{parsed.query}', fragment: '{parsed.fragment}'")
        path = parsed.path.strip("/")
        
        print(f"DEBUG: Received POST request to path: '{parsed.path}' -> stripped: '{path}'")

        if not path:
            print("DEBUG: Empty path, returning 404")
            self.send_response(404)
            self.end_headers()
            return

        # For JSON-RPC, the actual tool name should come from params.name.
        # Keep the path only as fallback for legacy direct tool endpoints.
        path_segments = path.split("/")
        tool_name = path_segments[-1] if path and path_segments[-1] != "message" else None
        print(f"DEBUG: Path segments: {path_segments}, initial tool_name from path: {tool_name}")

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length else ""
        
        print(f"DEBUG: Request body: '{body}'")

        try:
            jsonrpc_request = json.loads(body) if body else {}
            print(f"DEBUG: Parsed JSON-RPC request: {jsonrpc_request}")
        except json.JSONDecodeError as e:
            print(f"DEBUG: JSON decode error: {e}")
            self._send_json({"error": "Invalid JSON body"}, status=400)
            return

        # Extract parameters from JSON-RPC request
        tool_input = {}
        request_id = jsonrpc_request.get("id")
        
        # Parameters are nested under "params"
        params = jsonrpc_request.get("params", {})
        print(f"DEBUG: Params from request: {params}")
        if isinstance(params, dict):
            # Tool name comes from params.name
            if params.get("name"):
                tool_name = params.get("name")
            # Tool arguments come from params.arguments
            arguments = params.get("arguments", {})
            if isinstance(arguments, dict):
                tool_input.update(arguments)

        if not isinstance(tool_name, str) or not tool_name:
            print("DEBUG: No tool name found in path or params, returning 400")
            self._send_json({"error": "Missing tool name"}, status=400)
            return

        print(f"DEBUG: Final tool_name: '{tool_name}', tool_input: {tool_input}")

        try:
            result = asyncio.run(self._call_tool(tool_name, tool_input))
            print(f"DEBUG: Tool call successful, result: {result}")

            # Return JSON-RPC 2.0 response format
            jsonrpc_response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": result
            }
            self._send_json(jsonrpc_response)
        except Exception as exc:
            print(f"DEBUG: Tool call failed with error: {exc}")
            # Return JSON-RPC 2.0 error format
            jsonrpc_error = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32603,
                    "message": str(exc)
                }
            }
            self._send_json(jsonrpc_error, status=500)

    async def _list_tools(self):
        async with MCPClient(command=sys.executable, args=["mcp_server.py"]) as client:
            return await client.list_tools()

    async def _list_prompts(self):
        async with MCPClient(command=sys.executable, args=["mcp_server.py"]) as client:
            return await client.list_prompts()

    async def _list_resources(self):
        async with MCPClient(command=sys.executable, args=["mcp_server.py"]) as client:
            return await client.read_resource("docs://documents")

    async def _read_resource(self, uri: str):
        async with MCPClient(command=sys.executable, args=["mcp_server.py"]) as client:
            return await client.read_resource(uri)

    async def _get_prompt(self, prompt_name: str, args: dict):
        async with MCPClient(command=sys.executable, args=["mcp_server.py"]) as client:
            return await client.get_prompt(prompt_name, args)

    async def _call_tool(self, tool_name: str, tool_input: dict):
        async with MCPClient(command=sys.executable, args=["mcp_server.py"]) as client:
            tool_output = await client.call_tool(tool_name, tool_input)

        if tool_output is None:
            return "successful"

        # Extract the actual content from CallToolResult
        if hasattr(tool_output, 'content'):
            content = tool_output.content
            if isinstance(content, list) and len(content) > 0:
                # Return the first content item
                item = content[0]
                # Try to extract the most appropriate data (ignore linter warnings)
                try:
                    if hasattr(item, 'text'):  # type: ignore
                        return item.text  # type: ignore
                    elif hasattr(item, 'data'):  # type: ignore
                        return item.data  # type: ignore
                    elif hasattr(item, 'resource'):  # type: ignore
                        return str(item.resource)  # type: ignore
                    else:
                        return str(item)
                except Exception:
                    return str(item)
            else:
                return "successful"

        # Fallback to previous serialization methods
        if hasattr(tool_output, "dict"):
            return tool_output.dict()
        if hasattr(tool_output, "json"):
            try:
                return json.loads(tool_output.json())
            except Exception:
                pass
        if hasattr(tool_output, "__dict__"):
            return vars(tool_output)

        return str(tool_output)


def run_server(host: str = HOST, port: int = PORT) -> None:
    server = HTTPServer((host, port), MCPProxyHandler)
    print(f"HTTP MCP proxy running at http://{host}:{port}")
    print(f"  GET /tools -> list available tools")
    print(f"  GET /prompts -> list available prompts")
    print(f"  GET /prompt?name=<prompt_name>&... -> get prompt messages")
    print(f"  GET /resources -> list resources")
    print(f"  GET /resources?uri=docs://documents/<doc_id> -> read a resource")
    print(f"  GET /.../{{tool_name}}?param=value -> call tool with query params")
    print(f"  POST /.../{{tool_name}} (JSON-RPC 2.0 body) -> call tool with JSON-RPC request")
    server.serve_forever()


if __name__ == "__main__":
    run_server()
