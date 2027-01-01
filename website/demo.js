// Ports of the counters in valid_social_cli/text.py.
const segments = new Intl.Segmenter("en", { granularity: "grapheme" });
const graphemes = (text) => Array.from(segments.segment(text), (s) => s.segment);
const EMOJI = /\p{Emoji_Presentation}|\p{Regional_Indicator}|\p{Extended_Pictographic}\uFE0F|[#*0-9]\uFE0F?\u20E3|\p{Extended_Pictographic}\u200D/u;
const BARE = /(?<![\p{L}\p{N}_@/.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:com|org|net|io|dev|app|co|ai|me|edu|gov|info|biz|xyz|tech|blog|shop|site|online|uk|us|de|fr|es|it|nl|ng|ca|au|in|eu|social|so|sh|gg|tv|fm|ly|to)(?![\p{L}\p{N}_])(?:\/[^\s<>"]*)?/giu;

function withoutLinks(text) {
  let links = 0;
  const rest = text.replace(/https?:\/\/[^\s<>"'“”]+/gi, (match) => {
    let url = match;
    while (url && (".,;:!?…'\"”’".includes(url.at(-1)) || (url.endsWith(")") && url.split("(").length < url.split(")").length))) url = url.slice(0, -1);
    if (url.length <= "https://".length) return match;
    links += 1;
    return match.slice(url.length);
  });
  return { rest, links };
}
const light = (c) => c <= 4351 || (c >= 8192 && c <= 8205) || (c >= 8208 && c <= 8223) || (c >= 8242 && c <= 8247);

export const plain = (text) => [...text].length;
export const bluesky = (text) => graphemes(text).length;
export function mastodon(text) {
  const { rest, links } = withoutLinks(text);
  return links * 23 + graphemes(rest.replace(/(@[\p{L}\p{N}_][\p{L}\p{N}_.-]*)@[\p{L}\p{N}_-]+(?:\.[\p{L}\p{N}_-]+)+/gu, "$1")).length;
}
export function x(text) {
  let { rest, links } = withoutLinks(text.normalize("NFC"));
  rest = rest.replace(BARE, () => { links += 1; return ""; });
  return links * 23 + graphemes(rest).reduce((sum, g) => sum + (EMOJI.test(g) ? 2 : [...g].reduce((n, ch) => n + (light(ch.codePointAt(0)) ? 1 : 2), 0)), 0);
}
export const threads = (text) => graphemes(text).reduce((sum, g) => sum + (EMOJI.test(g) ? new TextEncoder().encode(g).length : [...g].length), 0);

const NEEDS_MEDIA = "Add a picture or video";
const PLATFORMS = [
  ["X", 280, x], ["Bluesky", 300, bluesky], ["Mastodon", 500, mastodon], ["Threads", 500, threads],
  ["LinkedIn", 3000, plain], ["Facebook Page", 63206, plain], ["Instagram", 2200, plain, NEEDS_MEDIA], ["YouTube", 5000, plain, "Add a video"], ["TikTok", 2200, plain, NEEDS_MEDIA],
];

if (typeof document !== "undefined") {
  const post = document.getElementById("post");
  const cell = (tag, text, cls) => Object.assign(document.createElement(tag), { textContent: text, className: cls ?? "" });
  const draw = () => {
    const text = post.value.trim();
    document.getElementById("plats").replaceChildren(...PLATFORMS.map(([name, limit, count, extra]) => {
      const used = count(text);
      const row = cell("tr", "", used > limit ? "over" : "");
      const head = cell("th", name);
      head.scope = "row";
      const length = cell("td", used.toLocaleString("en"), "n");
      length.append(cell("i", ` of ${limit.toLocaleString("en")}`));
      row.append(head, length, cell("td", !text ? "Nothing to post yet" : used > limit ? `${(used - limit).toLocaleString("en")} too long` : extra ?? "Ready", "r"));
      return row;
    }));
  };
  post.addEventListener("input", draw);
  draw();
}
