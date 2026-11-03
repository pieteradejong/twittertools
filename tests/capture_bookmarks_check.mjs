// Runs scripts/capture_bookmarks.js against synthetic X responses in a fake
// window; used by tests/test_capture_bookmarks.py. Exits 1 on a mismatch.
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const src = fs.readFileSync(process.argv[2], "utf8");
const tweet = (id, text, user, quoted) => ({
  __typename: "Tweet", rest_id: id,
  core: { user_results: { result: { core: { screen_name: user } } } },
  legacy: { full_text: text, created_at: "Wed Jan 01 00:00:00 +0000 2025" },
  ...(quoted ? { quoted_status_result: { result: quoted } } : {}),
});
const page1 = { data: { bookmark_timeline_v2: { timeline: { instructions: [{ type: "TimelineAddEntries", entries: [
  { entryId: "tweet-11", content: { itemContent: { tweet_results: { result: tweet("11", "outer", "alice", tweet("99", "quoted", "q")) } } } },
  { entryId: "tweet-12", content: { itemContent: { tweet_results: { result: { __typename: "TweetWithVisibilityResults", tweet: { ...tweet("12", "short", "bob"), note_tweet: { note_tweet_results: { result: { text: "long version" } } } } } } } } },
  { entryId: "cursor-bottom-1", content: {} },
] }] } } } };
const page2 = { data: { bookmark_timeline_v2: { timeline: { instructions: [{ type: "TimelineAddEntries", entries: [{ entryId: "cursor-bottom-2", content: {} }] }] } } } };
const responses = [page1, page2];
const downloads = [];
let fetchCalls = 0;
class FakeXHR { open() {} }
const ctx = {
  console: { log: () => {}, warn: console.warn },
  setTimeout, Promise, JSON, Map, Set, Object, String, Date,
  XMLHttpRequest: FakeXHR,
  URL: { createObjectURL: () => "blob:x", revokeObjectURL() {} },
  Blob: class { constructor(parts) { this.text = parts.join(""); } },
  document: { body: { scrollHeight: 1 }, createElement: () => ({ click() { downloads.push(this); } }) },
};
ctx.window = ctx;
ctx.window.scrollTo = () => {};
ctx.fetch = async (url) => { fetchCalls++; const body = JSON.stringify(responses.shift() ?? {}); return { clone: () => ({ text: async () => body }) }; };
vm.createContext(ctx);
vm.runInContext(src, ctx);
const f = ctx.window.fetch;
await f("https://x.com/i/api/graphql/abc/Bookmarks?variables=1");
await f("https://x.com/i/api/graphql/abc/Bookmarks?variables=2");
await f("https://x.com/i/api/graphql/abc/HomeTimeline");
await new Promise((r) => setTimeout(r, 10));
assert.deepEqual({ ...ctx.window.twBookmarks.status() }, { pages: 2, bookmarks: 2, complete: true });
let saved;
ctx.Blob = class { constructor(p) { saved = JSON.parse(p.join("")); } };
ctx.window.twBookmarks.save();
assert.equal(saved.format, "twittertools-bookmark-capture/1");
assert.equal(saved.complete, true);
// The quoted tweet (99) is not a bookmark; a long post keeps its full text.
assert.deepEqual(saved.tweets.map((t) => [t.id, t.text, t.author]), [["11", "outer", "alice"], ["12", "long version", "bob"]]);
assert.equal(fetchCalls, 3, "every request passes through");
assert.equal(downloads.length, 1);
console.log("ok");
