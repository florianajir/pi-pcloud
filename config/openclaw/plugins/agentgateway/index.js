/**
 * Gives the `agentgateway` model provider a replay policy of its own, so that
 * OpenClaw sends every tool-call id back to agentgateway exactly as it came.
 *
 * agentgateway's gemini provider carries Gemini 3's thought signature inside
 * the tool-call id (`<id>__thought__<signature>`), and Gemini refuses the next
 * step of a tool loop without it: 400 "Function call is missing a
 * thought_signature". For an OpenAI-compatible provider that no plugin owns,
 * OpenClaw rewrites every id to at most 40 alphanumeric characters before each
 * model request, which drops the signature. A provider plugin's policy
 * replaces that fallback; this one is the fallback minus the id rewrite.
 *
 * A plain object rather than OpenClaw's buildOpenAICompatibleReplayPolicy:
 * that builder is not part of the SDK offered to plugins outside the image.
 */

const OPENAI_COMPLETIONS_REPLAY_POLICY_WITHOUT_ID_REWRITE = {
  applyAssistantFirstOrderingFix: true,
  validateGeminiTurns: true,
  validateAnthropicTurns: true,
  dropReasoningFromHistory: true,
};

export default {
  id: "agentgateway",
  name: "agentgateway",
  description: "Replay policy for the stack's agentgateway model route: tool-call ids go back unchanged.",
  register(api) {
    api.registerProvider({
      id: "agentgateway",
      label: "agentgateway",
      auth: [],
      buildReplayPolicy: () => ({ ...OPENAI_COMPLETIONS_REPLAY_POLICY_WITHOUT_ID_REWRITE }),
    });
  },
};
