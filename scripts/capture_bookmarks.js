/*
 * Capture your X bookmarks to a local JSON file (twittertools-bookmark-capture/1).
 *
 * X archive exports don't include bookmarks, and the API returns only the most
 * recent ones. This snippet records what x.com itself loads while you scroll
 * your bookmarks page, then saves it as a file on your machine.
 *
 * What it does and doesn't do:
 * - Wraps fetch and XMLHttpRequest so it can read the *responses* of X's own
 *   `Bookmarks` GraphQL requests. Requests pass through unchanged.
 * - Never reads request headers, cookies or tokens, and makes no network
 *   requests of its own. Scrolling makes the page load the next batch itself.
 * - Keeps per tweet only: id, text, author handle, created_at.
 * - Saves with a local download (Blob); nothing is uploaded anywhere.
 *
 * Use:
 * 1. Open https://x.com/home (not the bookmarks page: the first batch loads
 *    with the page, before the snippet could see it).
 * 2. DevTools -> Console. Read this file, then paste it (Chrome asks you to
 *    type "allow pasting" the first time).
 * 3. Click "Bookmarks" in the sidebar. Run `twBookmarks.scroll()`; it scrolls
 *    until X has nothing more to load, then saves the file. Or scroll by hand
 *    and run `twBookmarks.save()`.
 * 4. Move bookmarks-<time>.json into twittertools/data/bookmark-captures/ and
 *    run `python -m src.archive_db build`.
 *
 * `complete` is true only if X returned a page with no more tweets, i.e. the
 * scroll reached the end. A partial capture is still imported, but doesn't
 * count for "still bookmarked" (src/archive_db.py).
 */
(() => {
  if (window.twBookmarks) {
    console.log("twBookmarks is already installed:", window.twBookmarks.status());
    return;
  }
  const FORMAT = "twittertools-bookmark-capture/1";
  const IS_BOOKMARKS = /\/graphql\/[^/]+\/Bookmarks\b/;
  const tweets = new Map();
  let pages = 0;
  let complete = false;

  const screenName = (result) => {
    const user = result?.core?.user_results?.result;
    return user?.core?.screen_name ?? user?.legacy?.screen_name ?? null;
  };

  // Every tweet object anywhere in a response: robust to X moving things around.
  const collect = (node, found) => {
    if (!node || typeof node !== "object") return;
    const t = node.__typename === "TweetWithVisibilityResults" ? node.tweet : node;
    if (t && typeof t.rest_id === "string" && t.legacy && "full_text" in t.legacy) {
      found.push({
        id: t.rest_id,
        text: t.note_tweet?.note_tweet_results?.result?.text ?? t.legacy.full_text,
        author: screenName(t),
        created_at: t.legacy.created_at ?? null,
      });
    }
    for (const v of Object.values(node)) collect(v, found);
  };

  const record = (url, body) => {
    if (!IS_BOOKMARKS.test(url)) return;
    let data;
    try {
      data = JSON.parse(body);
    } catch {
      return;
    }
    const found = [];
    collect(data, found);
    pages += 1;
    // Quoted tweets are collected too; a bookmark is the outer one, listed first per entry.
    const entries = [];
    for (const ins of data?.data?.bookmark_timeline_v2?.timeline?.instructions ?? []) {
      for (const e of ins.entries ?? []) {
        if (e.entryId?.startsWith("tweet-")) entries.push(e.entryId.slice(6));
      }
    }
    const keep = entries.length ? new Set(entries) : null;
    let added = 0;
    for (const t of found) {
      if (keep && !keep.has(t.id)) continue;
      if (!tweets.has(t.id)) added += 1;
      tweets.set(t.id, t);
    }
    if (entries.length === 0 && found.length === 0) complete = true;
    console.log(`twBookmarks: page ${pages}, +${added}, ${tweets.size} total${complete ? " (end reached)" : ""}`);
  };

  const origFetch = window.fetch;
  window.fetch = async function (...args) {
    const res = await origFetch.apply(this, args);
    try {
      const url = typeof args[0] === "string" ? args[0] : args[0]?.url ?? "";
      if (IS_BOOKMARKS.test(url)) res.clone().text().then((b) => record(url, b));
    } catch (e) {
      console.warn("twBookmarks:", e);
    }
    return res;
  };

  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    if (IS_BOOKMARKS.test(String(url))) {
      this.addEventListener("load", () => {
        try {
          record(String(url), this.responseText);
        } catch (e) {
          console.warn("twBookmarks:", e);
        }
      });
    }
    return origOpen.call(this, method, url, ...rest);
  };

  const save = () => {
    const capturedAt = new Date().toISOString();
    const data = { format: FORMAT, captured_at: capturedAt, complete, tweets: [...tweets.values()] };
    const blob = new Blob([JSON.stringify(data, null, 1)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `bookmarks-${capturedAt.replace(/[:.]/g, "")}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    console.log(`twBookmarks: saved ${tweets.size} bookmarks, complete=${complete}`);
  };

  // Scroll until the end is reached or nothing new arrives for `patience` rounds.
  const scroll = async ({ delayMs = 1500, patience = 8 } = {}) => {
    let idle = 0;
    let last = tweets.size;
    while (!complete && idle < patience) {
      window.scrollTo(0, document.body.scrollHeight);
      await new Promise((r) => setTimeout(r, delayMs));
      idle = tweets.size === last ? idle + 1 : 0;
      last = tweets.size;
    }
    if (!complete) console.warn("twBookmarks: stopped without reaching the end; saving as partial");
    save();
  };

  const status = () => ({ pages, bookmarks: tweets.size, complete });
  window.twBookmarks = { save, scroll, status };
  console.log("twBookmarks installed. Open Bookmarks, then run twBookmarks.scroll()");
})();
