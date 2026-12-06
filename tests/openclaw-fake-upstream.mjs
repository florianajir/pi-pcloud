// agentgateway's /assistant/v1 route in front of Gemini 3, as far as a tool
// loop can tell: the tool call it answers carries the thought signature inside
// its id, as agentgateway's gemini provider puts it there, and a follow-up
// whose tool call lost the signature is refused the way Gemini refuses it.
// Run next to the agent by openclaw-config-contract.py, on the loopback of a
// container with no network.
//
// Given a tool call (JSON {name, arguments}) and a text, it makes that call
// instead, and answers the follow-up only if the tool's result holds the text.
import { createServer } from "node:http";

const PORT = Number(process.argv[2]);
const DONE = process.argv[3];
const CALL = process.argv[4] ? JSON.parse(process.argv[4]) : null;
const EXPECTED_RESULT = process.argv[5] ?? "";
const SIGNED_ID = "call_contract__thought__Cv8BAb4+9vcontract/test+signature==";

function completion(stream, message, finishReason) {
  const usage = { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 };
  const base = { id: "chatcmpl-contract", created: 0, model: "assistant" };
  if (!stream) {
    return {
      type: "application/json",
      body: JSON.stringify({
        ...base,
        object: "chat.completion",
        choices: [{ index: 0, message: { role: "assistant", content: null, ...message }, finish_reason: finishReason }],
        usage,
      }),
    };
  }
  const chunk = (delta, finish, extra = {}) =>
    `data: ${JSON.stringify({ ...base, object: "chat.completion.chunk", choices: [{ index: 0, delta, finish_reason: finish }], ...extra })}\n\n`;
  const streamed = { ...message };
  if (streamed.tool_calls) streamed.tool_calls = streamed.tool_calls.map((call, index) => ({ index, ...call }));
  return {
    type: "text/event-stream",
    body: chunk({ role: "assistant", ...streamed }, null) + chunk({}, finishReason, { usage }) + "data: [DONE]\n\n",
  };
}

function reply(res, status, type, body) {
  res.writeHead(status, { "content-type": type });
  res.end(body);
}

function refuse(res, why) {
  const message = `Function call is missing a thought_signature in functionCall parts (${why})`;
  reply(res, 400, "application/json", JSON.stringify({ error: { message, type: "invalid_request_error" } }));
}

function toolCallableWithoutArguments(tools) {
  const tool = (tools ?? []).find((t) => (t.function?.parameters?.required ?? []).length === 0);
  return tool?.function?.name;
}

function handle(body, res) {
  const messages = body.messages ?? [];
  const lastUser = messages.findLastIndex((m) => m.role === "user");
  const turn = messages.slice(lastUser + 1);
  if (!turn.some((m) => m.role === "tool")) {
    const name = CALL?.name ?? toolCallableWithoutArguments(body.tools);
    if (!name) return refuse(res, "no tool callable without arguments was offered");
    const args = CALL ? JSON.stringify(CALL.arguments) : "{}";
    const call = { id: SIGNED_ID, type: "function", function: { name, arguments: args } };
    const { type, body: out } = completion(body.stream, { tool_calls: [call] }, "tool_calls");
    return reply(res, 200, type, out);
  }
  const ids = turn.flatMap((m) => (m.role === "assistant" ? (m.tool_calls ?? []).map((c) => c.id ?? "") : []));
  if (!ids.includes(SIGNED_ID)) {
    return refuse(res, `the tool-call id came back as ${ids.map((id) => `${id.length} characters`).join(", ")}`);
  }
  const results = turn.filter((m) => m.role === "tool").map((m) => JSON.stringify(m.content));
  if (!results.some((result) => result.includes(EXPECTED_RESULT))) {
    const message = `the tool result lacked "${EXPECTED_RESULT}": ${results.join(" ").slice(0, 300)}`;
    return reply(res, 400, "application/json", JSON.stringify({ error: { message, type: "invalid_request_error" } }));
  }
  const { type, body: out } = completion(body.stream, { content: DONE }, "stop");
  return reply(res, 200, type, out);
}

createServer((req, res) => {
  let raw = "";
  req.on("data", (data) => {
    raw += data;
  });
  req.on("end", () => {
    if (req.method !== "POST" || !req.url.endsWith("/chat/completions")) return reply(res, 404, "text/plain", "");
    return handle(JSON.parse(raw), res);
  });
}).listen(PORT, "127.0.0.1");
