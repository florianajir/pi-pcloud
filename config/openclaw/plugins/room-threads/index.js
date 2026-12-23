/**
 * Matrix's requireMentionInBotThreads covers only the threads the bot started,
 * and these start with a person's message: the config lets every room message
 * in, and this hook stops the ones not addressed to the assistant.
 */

const MAX_THREADS = 1000;
const MAX_OVERHEARD = 20;
const IGNORE = { handled: true, queuedFinal: false, counts: { tool: 0, block: 0, final: 0 } };

function overheardText(messages) {
  const lines = messages.map(({ sender, body }) => `- ${sender}: ${body}`);
  return `Said in the room before this message, and not addressed to you:\n${lines.join("\n")}`;
}

export default {
  id: "room-threads",
  name: "room-threads",
  description: "Answers a mention in a thread, then every message of that thread, and nothing else in the room.",
  register(api) {
    const { room, idleMinutes } = api.pluginConfig;
    const openThreads = api.runtime.state.openKeyedStoreV2({
      namespace: "open-threads",
      maxEntries: MAX_THREADS,
      defaultTtlMs: idleMinutes * 60_000,
    });
    // What a mention is told of the messages before it, which no session holds.
    // OpenClaw's own history (historyLimit) forgets a message this hook stops.
    let overheard = [];
    const contexts = new Map();

    async function isOpen(thread) {
      try {
        return (await openThreads.lookup(thread)) !== undefined;
      } catch (error) {
        api.logger?.warn?.(`room-threads: cannot tell whether a thread is open, message ignored: ${error.message}`);
        return false;
      }
    }

    async function keepOpen(thread) {
      try {
        await openThreads.register(thread, { open: true });
      } catch (error) {
        api.logger?.warn?.(`room-threads: the thread will need another mention: ${error.message}`);
      }
    }

    api.on(
      "reply_dispatch",
      async ({ ctx }) => {
        if (ctx.Provider !== "matrix" || ctx.GroupId !== room) return undefined;
        const { MessageSid: message, MessageThreadId: thread } = ctx;
        const place = thread === message ? "room" : thread;
        const open = await isOpen(thread);
        // A command needs no mention, and //new may carry a question.
        if (!open && !ctx.WasMentioned && ctx.CommandSource !== "text") {
          overheard.push({ message, place, sender: ctx.SenderName, body: ctx.BodyForAgent });
          overheard = overheard.slice(-MAX_OVERHEARD);
          return IGNORE;
        }
        await keepOpen(thread);
        if (!open && ctx.WasMentioned) {
          // The message a thread starts from was said in the room.
          const before = overheard.filter((said) => said.place === place || said.message === place);
          if (before.length) contexts.set(ctx.SessionKey, overheardText(before));
        }
        return undefined;
      },
      { eligibleDispatchKinds: ["agent"] },
    );

    api.on("before_prompt_build", (_event, ctx) => {
      const prependContext = contexts.get(ctx.sessionKey);
      if (!prependContext) return undefined;
      contexts.delete(ctx.sessionKey);
      return { prependContext };
    });
  },
};
