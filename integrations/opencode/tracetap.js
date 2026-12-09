// tracetap: capture OpenCode sessions as Parquet traces. Installed by `tracetap install opencode`.
export const TraceTap = async ({ $, directory }) => {
  const cmd = ["tracetap"];
  return {
    event: async ({ event }) => {
      if (event.type !== "session.idle") return;
      const sid = event.properties?.sessionID;
      if (!sid) return;
      try {
        await $`${cmd} hook opencode --session ${sid} --cwd ${directory}`.quiet().nothrow();
      } catch (_) {}
    },
  };
};
