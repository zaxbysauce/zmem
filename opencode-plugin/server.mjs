// The entry that OpenCode loads (package.json "main").
//
// The loader (1.18.3, plugin/shared.ts readV1Plugin) takes a default export
// { id, server }. For any other module it calls every export as a plugin, and
// it refuses the whole module when one export is not a function. index.mjs also
// exports constants and helpers, so OpenCode cannot load that file directly.
import zmemPlugin from "./index.mjs";

export default { id: "zmem-opencode", server: zmemPlugin };
