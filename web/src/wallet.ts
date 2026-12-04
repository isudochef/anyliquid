// One wallet interface for the app. Two implementations:
//  - Privy embedded wallet (email/passkey/social login, no seed phrase), used
//    when the server advertises a PRIVY_APP_ID.
//  - Dev wallet: a local key per email in localStorage. Paper mode only; it lets
//    the whole flow run without a Privy app.
import {
  createPublicClient, createWalletClient, custom, defineChain, http, type Hex, type WalletClient,
} from "viem";
import { privateKeyToAccount, generatePrivateKey } from "viem/accounts";
import { arbitrum, base, bsc, monad, type Chain } from "viem/chains";

// Arcus withdrawals land USDG here; the server drips the ETH for the one transfer out
export const robinhood = defineChain({
  id: 4663, name: "Robinhood Chain", nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
  rpcUrls: { default: { http: ["https://rpc.mainnet.chain.robinhood.com"] } },
  blockExplorers: { default: { name: "Blockscout", url: "https://robinhoodchain.blockscout.com" } },
});
// Katana Perps exits: one vbUSDC transfer to Relay (the server drips the ETH gas)
export const katana = defineChain({
  id: 747474, name: "Katana", nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
  rpcUrls: { default: { http: ["https://rpc.katana.network"] } },
  blockExplorers: { default: { name: "Katanascan", url: "https://katanascan.com" } },
});
// RISEx: the wallet only signs typed data on RISE Chain (RISEx pays every tx)
export const rise = defineChain({
  id: 4153, name: "RISE Chain", nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
  rpcUrls: { default: { http: ["https://rpc.risechain.com"] } },
  blockExplorers: { default: { name: "RISE Explorer", url: "https://explorer.risechain.com" } },
});

export type TypedData = {
  domain: Record<string, unknown>;
  types: Record<string, { name: string; type: string }[]>;
  primaryType: string;
  message: Record<string, unknown>;
};
/** Big integers travel as decimal strings (a uint128 nonce overflows a JS
 *  number); viem needs them as bigint. Walks nested structs and arrays. */
export function withBigInts(td: TypedData): TypedData {
  const conv = (type: string, v: unknown): unknown => {
    if (type.endsWith("[]")) return Array.isArray(v) ? v.map(x => conv(type.slice(0, -2), x)) : v;
    if (/^u?int\d*$/.test(type)) return typeof v === "string" && /^-?\d+$/.test(v) ? BigInt(v) : v;
    const fields = td.types[type];
    if (!fields || typeof v !== "object" || v === null) return v;
    const o = v as Record<string, unknown>;
    return Object.fromEntries(fields.map(f => [f.name, conv(f.type, o[f.name])]));
  };
  return { ...td, message: conv(td.primaryType, td.message) as Record<string, unknown> };
}

export type Tx = { chainId: number; to: string; data: string; value: string; label?: string };

// Solana side of the embedded wallet (Pacifica). Bytes in, bytes out.
export interface SolanaSigner {
  address: string;
  signMessage(message: Uint8Array): Promise<Uint8Array>;
  signTransaction(tx: Uint8Array): Promise<Uint8Array>;
}

export interface Wallet {
  address: `0x${string}`;
  kind: "privy" | "dev";
  signMessage(message: string): Promise<Hex>;
  signTypedData(td: TypedData): Promise<Hex>;
  sendTransaction(tx: Tx): Promise<Hex>;
  solana?: SolanaSigner;
}

export const b64 = {
  decode: (s: string) => Uint8Array.from(atob(s), c => c.charCodeAt(0)),
  encode: (b: Uint8Array) => btoa(String.fromCharCode(...b)),
};

export const arbClient = createPublicClient({ chain: arbitrum, transport: http() });
const bscClient = createPublicClient({ chain: bsc, transport: http() });
const monadClient = createPublicClient({ chain: monad, transport: http() });
const robinhoodClient = createPublicClient({ chain: robinhood, transport: http() });
const baseClient = createPublicClient({ chain: base, transport: http() });
const katanaClient = createPublicClient({ chain: katana, transport: http() });
const CHAINS: Record<number, { chain: Chain; client: typeof arbClient; gas: string }> = {
  [arbitrum.id]: { chain: arbitrum, client: arbClient, gas: "ETH on Arbitrum" },
  [bsc.id]: { chain: bsc, client: bscClient as unknown as typeof arbClient, gas: "BNB on BNB Chain" },
  // Perpl deposits / withdrawals: the server drips the MON for gas first
  [monad.id]: { chain: monad, client: monadClient as unknown as typeof arbClient, gas: "MON on Monad" },
  [robinhood.id]: { chain: robinhood, client: robinhoodClient as unknown as typeof arbClient, gas: "ETH on Robinhood Chain" },
  // Veranta setup (USDC approval, trading key) and exits: the server drips the ETH first
  [base.id]: { chain: base, client: baseClient as unknown as typeof arbClient, gas: "ETH on Base" },
  [katana.id]: { chain: katana, client: katanaClient as unknown as typeof arbClient, gas: "ETH on Katana" },
};

export function devWallet(email: string): Wallet {
  const slot = `devwallet:${email.toLowerCase()}`;
  let key: Hex | null = null;
  try { key = localStorage.getItem(slot) as Hex | null; } catch { /* storage blocked */ }
  if (!key) {
    key = generatePrivateKey();
    try { localStorage.setItem(slot, key); } catch { /* session-only key */ }
  }
  const account = privateKeyToAccount(key);
  return {
    address: account.address, kind: "dev",
    signMessage: (message) => account.signMessage({ message }),
    signTypedData: (td) => account.signTypedData(withBigInts(td) as never),
    sendTransaction: async () => {
      throw new Error("The dev wallet cannot send transactions. Use Privy for live mode.");
    },
  };
}

type Eip1193 = { request(args: { method: string; params?: unknown[] }): Promise<unknown> };

export async function privyWallet(w: {
  address: string; getEthereumProvider(): Promise<Eip1193>; switchChain(id: number): Promise<void>;
}): Promise<Wallet> {
  const provider = await w.getEthereumProvider();
  const address = w.address as `0x${string}`;
  const client: WalletClient = createWalletClient({ account: address, chain: arbitrum,
    transport: custom(provider) });
  const selfPaid = async (tx: Tx, chain: Chain): Promise<Hex> => {
    await w.switchChain(tx.chainId);
    return client.sendTransaction({
      account: address, chain, to: tx.to as Hex, data: tx.data as Hex,
      value: BigInt(tx.value || "0"),
    });
  };
  return {
    address, kind: "privy",
    signMessage: (message) => client.signMessage({ account: address, message }),
    signTypedData: (td) => client.signTypedData({ account: address, ...withBigInts(td) } as never),
    // The wallet pays its own gas: Arbitrum deposits when gasless is off, and the
    // BNB Chain leg of an Aster exit (the server drips the BNB for it first).
    sendTransaction: async (tx) => {
      const c = CHAINS[tx.chainId];
      if (!c) throw new Error(`Unsupported chain ${tx.chainId}`);
      const native = await c.client.getBalance({ address });
      if (native === 0n) throw new Error(`This step needs a little ${c.gas} for gas.`);
      const hash = await selfPaid(tx, c.chain);
      const rc = await c.client.waitForTransactionReceipt({ hash });
      if (rc.status !== "success") throw new Error(`transaction reverted: ${hash}`);
      return hash;
    },
  };
}
