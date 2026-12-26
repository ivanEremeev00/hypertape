// Checks the connect page without a browser or any package: node docs/test_connect.cjs
// tests/test_copybot_connect.py covers the signing flow and compares signatures with the official SDK.
"use strict";
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");

const BUILDER = "0xA166AB3eA874981B6758D110F7640aDa73974824";
const page = readFileSync(join(__dirname, "connect.html"), "utf8");

// One inline script, and the policy allows exactly that script and the two Hyperliquid hosts.
const scripts = [...page.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)];
assert.equal(scripts.length, 1, "expected exactly one script");
const script = scripts[0][1];
const policy = Object.fromEntries(
  page.match(/Content-Security-Policy" content="([^"]+)"/)[1].split(";").map((rule) => {
    const [name, ...values] = rule.trim().split(/\s+/);
    return [name, values.join(" ")];
  }),
);
const digest = createHash("sha256").update(script).digest("base64");
assert.equal(policy["script-src"], `'sha256-${digest}'`, "the policy hash does not match the script");
assert.equal(policy["default-src"], "'none'");
assert.equal(policy["connect-src"], "https://api.hyperliquid.xyz https://api.hyperliquid-testnet.xyz");
assert.equal(policy["form-action"], "'none'");
assert.equal(policy["font-src"], "'self'");
assert.doesNotMatch(page, /src="(?:https?:)?\/\/|@import|url\("?(?!"?\/fonts\/)|<link[^>]+stylesheet|\son\w+="/, "the page loads something else");

// The payload builders, run alone.
const payloads = script.split("// payloads:start")[1].split("\n").slice(1).join("\n").split("// payloads:end")[0];
const run = (expression) => JSON.parse(vm.runInNewContext(`${payloads}\nJSON.stringify(${expression})`));
const nonce = 1798000000000;

const fee = run(`builderAction(MAX_FEE_RATE, "mainnet", 42161, ${nonce})`);
assert.equal(fee.type, "approveBuilderFee");
assert.equal(fee.maxFeeRate, "0.03%");
assert.equal(fee.builder, BUILDER.toLowerCase());
assert.equal(fee.hyperliquidChain, "Mainnet");
assert.equal(run(`builderAction("0%", "mainnet", 42161, ${nonce})`).maxFeeRate, "0%");

const agent = run(`agentAction("0x${"2A".repeat(20)}", 30, "testnet", 42161, ${nonce})`);
assert.equal(agent.type, "approveAgent");
assert.equal(agent.agentAddress, "0x" + "2a".repeat(20));
assert.equal(agent.agentName, `hypertape-copy valid_until ${nonce + 30 * 86_400_000}`);
assert.equal(agent.hyperliquidChain, "Testnet");
assert.equal(run(`typedData(${JSON.stringify(agent)})`).primaryType, "HyperliquidTransaction:ApproveAgent");

assert.equal(run(`looksLikeKey("${"a1".repeat(32)}")`), true);
assert.equal(run(`looksLikeKey("0x${"a1".repeat(20)}")`), false);

// What the visitor must be told before signing.
for (const text of [BUILDER, "0.03% builder fee per fill, on top of Hyperliquid's fee.", "never asks for a private key"]) {
  assert.ok(page.includes(text), `missing on the page: ${text}`);
}
console.log("docs/connect.html: all checks passed");
