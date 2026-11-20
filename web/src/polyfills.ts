// Privy's wallet internals expect Node's Buffer as a global. Must load first.
import { Buffer } from "buffer";

const g = globalThis as unknown as { Buffer?: typeof Buffer; global?: typeof globalThis };
g.Buffer ??= Buffer;
g.global ??= globalThis;
