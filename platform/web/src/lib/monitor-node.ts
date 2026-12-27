"use client";

// Patch D62b: which node's Monitor backend the page below is reading. The Monitor page wraps its whole body in this
// context and gives it `key={node}`, so a switch between Demo and Mainnet unmounts every panel (and with it every poll,
// cache and WebSocket) before the other node's panels mount: nothing of one node is ever drawn under the other's label.
// Outside the Monitor page the default is the demo node (what the pages always read).

import { createContext, useContext } from "react";
import type { NodeId } from "./types.ts";

export const MonitorNodeContext = createContext<NodeId>("demo");

export function useMonitorNode(): NodeId {
  return useContext(MonitorNodeContext);
}
