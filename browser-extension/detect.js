// Decides which network requests are downloadable media. Pure functions: no browser APIs,
// so tests/test_extension.mjs can run them under Node.

const MANIFEST_TYPES = [
  [/mpegurl/i, "HLS"], [/dash\+xml/i, "DASH"], [/vnd\.ms-sstr\+xml/i, "Smooth"], [/f4m/i, "HDS"],
];
const MANIFEST_EXT = { m3u8: "HLS", mpd: "DASH", f4m: "HDS", ism: "Smooth" };
const MEDIA_EXT = { mp4: "MP4", m4v: "MP4", webm: "WebM", mov: "MOV", mkv: "MKV", flv: "FLV", avi: "AVI", ogv: "OGG",
                    mp3: "MP3", m4a: "M4A", aac: "AAC", ogg: "OGG", opus: "Opus", wav: "WAV", flac: "FLAC" };
const MIME_LABELS = {
  MPEG: "MP3", "X-MATROSKA": "MKV", QUICKTIME: "MOV", "X-MSVIDEO": "AVI",
  "X-FLV": "FLV", "X-M4A": "M4A", "MP4A-LATM": "AAC", "3GPP": "3GP",
};
const AUDIO_EXT = new Set(["mp3", "m4a", "aac", "ogg", "opus", "wav", "flac"]);
// pieces of a stream, not something to download on its own
const SEGMENT_RE = /\.(ts|m4s|cmfv|cmfa|m4f|vtt|webvtt|key)(\?|$)|init\.(mp4|m4s)|\/range\/\d+-\d+|[?&](range|bytestart|byterange)=|\/QualityLevels\(/i;
// "part2.mp4" is as likely to be a whole video as a piece of one: by its name alone, only a small or unsized file is a piece
const SOFT_SEGMENT_RE = /[/_-](seg|segment|chunk|frag|fragment|part)[-_]?\d+/i;
const MAX_SOFT_SEGMENT = 8 * 1024 * 1024;
// sites Grab already understands from the page link (better titles, all qualities, audio merged)
const NATIVE_HOSTS = /(^|\.)(googlevideo\.com|youtube\.com|ytimg\.com|ggpht\.com)$/i;
// ad / tracking players whose clips nobody wants
const AD_HOSTS = /(doubleclick\.net|googlesyndication\.com|imasdk\.googleapis\.com|adnxs\.com|moatads\.com|spotxchange\.com|springserve\.com|innovid\.com|teads\.tv|2mdn\.net|popads\.net|popcash\.net|propellerads\.com|exoclick\.com|juicyads\.com|trafficjunky\.net|hilltopads\.net|adsterra\.com|clickadu\.com|tsyndicate\.com|realsrv\.com|taboola\.com|outbrain\.com)/i;

const MIN_PROGRESSIVE = 400 * 1024;  // smaller video/audio files are previews, sprites or UI sounds
const MIN_FETCHED = 2 * 1024 * 1024; // a file the page fetch()es rather than plays must be at least this big

export function header(headers, name) {
  const h = (headers || []).find((x) => x.name.toLowerCase() === name);
  return h ? h.value : "";
}

export function totalSize(headers) {
  const range = header(headers, "content-range");            // "bytes 0-1023/987654"
  const m = range.match(/\/(\d+)\s*$/);
  if (m) return Number(m[1]);
  const len = Number(header(headers, "content-length"));
  return Number.isFinite(len) && len > 0 ? len : null;
}

function extOf(url) {
  try {
    const path = new URL(url).pathname.toLowerCase();
    const last = path.split("/").pop();
    return last.includes(".") ? last.split(".").pop() : "";
  } catch { return ""; }
}

/**
 * Look at one finished request and say whether it's media worth offering.
 * Returns null, or {kind: "HLS"|"DASH"|"MP4"|..., manifest: bool, size, audio: bool}.
 */
export function classify({ url, type, statusCode, responseHeaders }) {
  if (!/^https?:/i.test(url) || (statusCode && statusCode >= 400)) return null;
  let host = "";
  try { host = new URL(url).hostname; } catch { return null; }
  if (NATIVE_HOSTS.test(host) || AD_HOSTS.test(host)) return null;
  const ctype = header(responseHeaders, "content-type").toLowerCase();
  const cd = header(responseHeaders, "content-disposition");
  const cdExt = /filename\*?=(?:UTF-8'')?["']?[^"';]+\.([a-z0-9]{2,5})/i.exec(cd)?.[1]?.toLowerCase() || "";
  const ext = extOf(url) || cdExt;
  const size = totalSize(responseHeaders);

  for (const [re, kind] of MANIFEST_TYPES) if (re.test(ctype)) return { kind, manifest: true, size, audio: false };
  if (MANIFEST_EXT[ext] && !/text\/html/.test(ctype)) return { kind: MANIFEST_EXT[ext], manifest: true, size, audio: false };
  if (/\/manifest(\(format=[^)]*\))?$/i.test(new URL(url).pathname) && /\.ism/i.test(url)) return { kind: "Smooth", manifest: true, size, audio: false };
  // a playlist named only in the query ("/get?file=master.m3u8"): the background reads it to make sure
  const named = /\.(m3u8|mpd)(?=$|[&#;%])/i.exec(new URL(url).search);
  if (named && !/html|json|javascript|css|^image\//.test(ctype)) {
    return { kind: named[1].toLowerCase() === "mpd" ? "DASH" : "HLS", manifest: true, size, audio: false, guessed: true };
  }

  if (SEGMENT_RE.test(url) || (SOFT_SEGMENT_RE.test(url) && (size === null || size < MAX_SOFT_SEGMENT))) return null;
  const isMediaType = /^(video|audio)\//.test(ctype) && !/mp2t/.test(ctype);
  const rawSub = isMediaType ? ctype.split("/")[1].split(";")[0].trim().toUpperCase() : "";
  // A <video>/<audio> tag asked for it but the server doesn't say what it is (signed CDN links, application/octet-stream):
  // the browser is playing it, so it's media.
  const unlabelled = type === "media" && !isMediaType && !MEDIA_EXT[ext] && (!ctype || /octet-stream|binary|^application\/(mp4|ogg|x-)/.test(ctype));
  const kind = MEDIA_EXT[ext] || (isMediaType ? (MIME_LABELS[rawSub] || rawSub.replace(/^X-/, "")) : unlabelled ? "Video" : null);
  if (!kind || (!isMediaType && !MEDIA_EXT[ext] && !unlabelled)) return null;
  if (ctype && !isMediaType && !unlabelled && !/octet-stream|binary/.test(ctype)) return null;   // e.g. an .mp4 URL that returned HTML
  if (size !== null && size < MIN_PROGRESSIVE) return null;
  // <video src> requests are type "media"; players that fetch() whole files are fine too if big enough
  // a whole video file the player fetch()es in one go, without saying how big it is (streamed, chunked)
  const wholeVideo = size === null && /^video\//.test(ctype) && /^(mp4|m4v|webm|mov|mkv)$/.test(extOf(url));
  if (type !== "media" && !wholeVideo && (size === null || size < MIN_FETCHED)) return null;
  const audio = ctype.startsWith("audio/") || (!ctype.startsWith("video/") && AUDIO_EXT.has(ext));
  // no media extension in the link itself: Grab must be told it's a plain file (yt-dlp can't tell what it is)
  return { kind, manifest: false, size, audio, ...(MEDIA_EXT[extOf(url)] ? {} : { direct: true }) };
}

/**
 * For a request classify() turned down but that looks like media: why, so the popup can list it ("show everything")
 * for someone who knows it's their video. {why: "piece" | "small" | "fetched", kind, size, direct}, or null.
 */
export function explain({ url, type, statusCode, responseHeaders }) {
  if (!/^https?:/i.test(url) || (statusCode && statusCode >= 400)) return null;
  let host = "";
  try { host = new URL(url).hostname; } catch { return null; }
  if (NATIVE_HOSTS.test(host) || AD_HOSTS.test(host)) return null;
  const ctype = header(responseHeaders, "content-type").toLowerCase();
  const ext = extOf(url);
  const size = totalSize(responseHeaders);
  const mediaType = /^(video|audio)\//.test(ctype);
  if (/html|json|javascript|css|^image\//.test(ctype) || !(mediaType || MEDIA_EXT[ext] || type === "media")) return null;
  if (SEGMENT_RE.test(url) || /mp2t/.test(ctype) || (SOFT_SEGMENT_RE.test(url) && (size === null || size < MAX_SOFT_SEGMENT))) return { why: "piece", size };
  const kind = MEDIA_EXT[ext] || (mediaType ? (MIME_LABELS[ctype.split("/")[1].split(";")[0].trim().toUpperCase()] || ctype.split("/")[1].split(";")[0].replace(/^x-/, "").toUpperCase()) : "Video");
  const direct = !MEDIA_EXT[extOf(url)];
  if (size !== null && size < MIN_PROGRESSIVE) return { why: "small", kind, size, direct };
  if (type !== "media" && (size === null || size < MIN_FETCHED)) return { why: "fetched", kind, size, direct };
  return null;
}

// Responses that don't say what they are (text/plain, octet-stream, plain XML) but may be a stream's playlist:
// the background reads the first bytes to see. Video DownloadHelper does the same.
const VAGUE_TYPE = /^(|text\/plain|text\/xml|application\/xml|application\/octet-stream|binary\/octet-stream|application\/binary|application\/x-mpegurl-text)$/;
const NOT_PLAYLIST_EXT = /^(js|mjs|css|json|html?|png|jpe?g|gif|webp|avif|svg|ico|woff2?|ttf|otf|wasm|map|rss|atom|mp4|m4s|m4v|webm|ts|aac|mp3|vtt|srt|key|zip|pdf)$/;
const MAX_SNIFF = 1536 * 1024;

/** Should this response be opened to see whether it's an HLS/DASH playlist? */
export function sniffable({ url, method, type, statusCode, responseHeaders }) {
  if ((method && method !== "GET") || !/^https?:/i.test(url) || (statusCode && statusCode >= 400)) return false;
  if (type !== "xmlhttprequest" && type !== "other") return false;
  let host = "";
  try { host = new URL(url).hostname; } catch { return false; }
  if (NATIVE_HOSTS.test(host) || AD_HOSTS.test(host) || SEGMENT_RE.test(url)) return false;
  const ctype = header(responseHeaders, "content-type").toLowerCase().split(";")[0].trim();
  if (!VAGUE_TYPE.test(ctype) || NOT_PLAYLIST_EXT.test(extOf(url))) return false;
  const size = totalSize(responseHeaders);
  return size === null || size <= MAX_SNIFF;
}

/** What a playlist's text says it is: "HLS", "DASH", or "" (not a playlist). */
export function sniffKind(text) {
  const head = String(text || "").slice(0, 4096).replace(/^\uFEFF/, "").trimStart();
  if (head.startsWith("#EXTM3U")) return "HLS";
  if (/<MPD[\s>]/.test(head)) return "DASH";
  return "";
}

/** Parse an HLS playlist: master (variants with resolutions) or media (duration). */
export function parseHls(text, baseUrl) {
  if (!text || !text.trimStart().startsWith("#EXTM3U")) return null;
  const lines = text.split(/\r?\n/);
  const variants = [], renditions = [];
  let duration = 0, segments = 0, encrypted = false, ended = false;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (line.startsWith("#EXT-X-STREAM-INF")) {
      const res = /RESOLUTION=(\d+)x(\d+)/i.exec(line);
      const bw = /BANDWIDTH=(\d+)/i.exec(line);
      const codecs = /CODECS="([^"]+)"/i.exec(line);
      const fps = /FRAME-RATE=([\d.]+)/i.exec(line);
      let j = i + 1;
      while (j < lines.length && (!lines[j].trim() || lines[j].startsWith("#"))) j++;
      if (j < lines.length) {
        const entry = { url: new URL(lines[j].trim(), baseUrl).href, height: res ? Number(res[2]) : null,
                        bandwidth: bw ? Number(bw[1]) : null };
        if (codecs) entry.codecs = codecs[1];
        if (fps) entry.fps = Math.round(Number(fps[1]));
        variants.push(entry);
      }
    } else if (/^#EXT-X-(MEDIA|I-FRAME-STREAM-INF):/i.test(line)) {
      const uri = /URI="([^"]+)"/i.exec(line);  // separate audio track, subtitles or trick-play: part of this stream
      if (uri) renditions.push(new URL(uri[1], baseUrl).href);
    } else if (/^#EXT-X-(ENDLIST|PLAYLIST-TYPE:VOD)/i.test(line)) {
      ended = true;
    } else if (line.startsWith("#EXTINF")) {
      duration += parseFloat(line.slice(8)) || 0;
      segments++;
    } else if (/^#EXT-X-(?:SESSION-)?KEY:.*METHOD=(SAMPLE-AES(?:-CENC|-CTR)?)/i.test(line)
               || /KEYFORMAT="com\.(apple\.streamingkeydelivery|widevine|microsoft\.playready)/i.test(line)
               || /edef8ba9|9a04f079|94ce86fb/i.test(line)) {
      encrypted = true;  // DRM (FairPlay/Widevine/PlayReady): can't be downloaded
    }
  }
  if (variants.length) {
    const heights = variants.map((v) => v.height).filter(Boolean);
    return { master: true, variants, renditions, maxHeight: heights.length ? Math.max(...heights) : null, drm: encrypted };
  }
  return { master: false, duration: segments ? duration : null, segments, drm: encrypted, live: segments > 0 && !ended };
}

/** Is this DASH manifest DRM-protected? */
export function dashHasDrm(text) {
  return /<ContentProtection[^>]+(edef8ba9|9a04f079|94ce86fb|urn:uuid)/i.test(text || "");
}

/** Is this DASH manifest a live stream (it never ends)? */
export function dashIsLive(text) {
  return /<MPD[^>]*\stype=["']dynamic["']/i.test(text || "");
}

/** Parse ISO-8601 duration ("PT1H2M15.5S") into seconds, or null. */
export function parseIsoDuration(s) {
  const m = /^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$/i.exec(String(s || "").trim());
  if (!m) return null;
  const total = (Number(m[1] || 0) * 86400) + (Number(m[2] || 0) * 3600) + (Number(m[3] || 0) * 60) + Number(m[4] || 0);
  return total > 0 ? total : null;
}

/** Parse a DASH MPD manifest: max resolution, duration, variants, DRM, and live status. */
export function parseDash(text, baseUrl = "") {
  if (!text || !/<MPD[\s>]/i.test(text)) return null;
  const drm = dashHasDrm(text);
  const live = dashIsLive(text);
  const durM = /mediaPresentationDuration=["']([^"']+)["']/i.exec(text);
  const duration = durM ? parseIsoDuration(durM[1]) : null;
  const variants = [];
  const seen = new Set();
  for (const m of text.matchAll(/<Representation\b([^>]*)>/gi)) {
    const attrs = m[1];
    const h = Number(/\bheight=["'](\d+)["']/i.exec(attrs)?.[1] || 0) || null;
    const bw = Number(/\bbandwidth=["'](\d+)["']/i.exec(attrs)?.[1] || 0) || null;
    const codecs = /\bcodecs=["']([^"']+)["']/i.exec(attrs)?.[1] || "";
    const mime = /\bmimeType=["']([^"']+)["']/i.exec(attrs)?.[1] || "";
    if (/^audio\//i.test(mime) && !h) continue;
    if (!h && !bw) continue;
    const key = `${h || 0}:${bw || 0}`;
    if (seen.has(key)) continue;
    seen.add(key);
    variants.push({ url: baseUrl || "", height: h, bandwidth: bw, ...(codecs ? { codecs } : {}) });
  }
  const heights = variants.map((v) => v.height).filter(Boolean);
  return { maxHeight: heights.length ? Math.max(...heights) : null, duration, variants, drm, live };
}

// ---------------------------------------------------------------- auto-download

/** Did this request show the page is playing a video? (Even pieces count: YouTube, Instagram etc. only load pieces.) */
export function loadsVideo({ url, type, statusCode, responseHeaders }) {
  if (statusCode && statusCode >= 400) return false;
  let u;
  try { u = new URL(url); } catch { return false; }
  if (!/^https?:$/.test(u.protocol) || AD_HOSTS.test(u.hostname)) return false;
  if (/(^|\.)googlevideo\.com$/i.test(u.hostname) && u.pathname.startsWith("/videoplayback")) return true;
  const ctype = header(responseHeaders, "content-type").toLowerCase();
  if (ctype.startsWith("video/") || /mpegurl|dash\+xml/.test(ctype)) return true;
  return type === "media" && !ctype.startsWith("audio/");
}

// Pages that are one video on a site Grab knows: downloading the page link beats the raw stream
// (best quality, audio merged, real title). Anything else (feeds, profiles, channels) is not one video.
const VIDEO_PATHS = [
  ["Instagram", /^instagram\.com$/, /^\/([\w.]+\/)?(p|reels?|tv)\/[\w-]+/],
  ["TikTok", /^tiktok\.com$/, /^\/@[^/]+\/video\/\d+/],
  ["X", /^(x|twitter)\.com$/, /^\/\w+\/status\/\d+/],
  ["Reddit", /^reddit\.com$/, /^\/(?:r|u|user)\/[\w-]+\/comments\/\w+/],
  ["Threads", /^threads\.(net|com)$/, /^\/(?:@[\w.]+\/post|post|t)\/[\w-]+/],
  ["Bluesky", /^bsky\.app$/, /^\/profile\/[^/]+\/post\/[\w-]+/],
  ["Facebook", /^facebook\.com$/, /^\/(reel\/\d+|share\/[rv]\/[\w-]+|[\w.]+\/videos\/[\w.-]+)/],
  ["Vimeo", /^vimeo\.com$/, /^\/\d+/],
  ["Dailymotion", /^dailymotion\.com$/, /^\/video\/\w+/],
  ["Twitch", /^twitch\.tv$/, /^\/(videos\/\d+|\w+\/clip\/[\w-]+)/],
  ["Twitch", /^clips\.twitch\.tv$/, /^\/[\w-]+/],
  ["Kick", /^kick\.com$/, /^\/[^/]+\/videos\/[\w-]+/],
  ["Rumble", /^rumble\.com$/, /^\/v[\w-]+-[^/]+\.html$/],
  ["Bilibili", /^bilibili\.com$/, /^\/video\/(BV[\w]+|av\d+)/],
  ["Streamable", /^streamable\.com$/, /^\/[\w-]+$/],
  ["Loom", /^loom\.com$/, /^\/share\/[\w-]+/],
];

/** The site's name and a clean link to the one video, if this page is a single video (else null). */
export function videoPage(url) {
  let u;
  try { u = new URL(url); } catch { return null; }
  if (!/^https?:$/.test(u.protocol)) return null;
  const host = siteOf(url);
  if (host === "youtube.com") {  // never the playlist (&list=) or a start time: just the video
    const v = u.pathname === "/watch" && u.searchParams.get("v");
    if (v && /^[\w-]{11}$/.test(v)) return { site: "YouTube", url: `https://www.youtube.com/watch?v=${v}` };
    const s = /^\/shorts\/([\w-]{11})/.exec(u.pathname);
    return s ? { site: "YouTube", url: `https://www.youtube.com/shorts/${s[1]}` } : null;
  }
  if (host === "youtu.be") {
    const v = /^\/([\w-]{11})/.exec(u.pathname);
    return v ? { site: "YouTube", url: `https://www.youtube.com/watch?v=${v[1]}` } : null;
  }
  if (host === "facebook.com" && /^\/watch\/?$/.test(u.pathname)) {
    const v = u.searchParams.get("v");
    return v && /^\d+$/.test(v) ? { site: "Facebook", url: `https://www.facebook.com/watch/?v=${v}` } : null;
  }
  for (const [site, hosts, path] of VIDEO_PATHS) {
    const m = hosts.test(host) && path.exec(u.pathname);
    if (m) return { site, url: u.origin + m[0] };
  }
  return null;
}

/** Host name as the user thinks of the site: "www.x.com" and "m.youtube.com" are "x.com" and "youtube.com". */
export function siteOf(url) {
  try { return new URL(url).hostname.toLowerCase().replace(/^(www|m|mobile|old|new)\./, ""); } catch { return ""; }
}

/** Is auto-download on for this page? settings: {all, sites: ["x.com", …]} (a site covers its subdomains). */
export function autoOn(page, { all = false, sites = [] } = {}) {
  const host = siteOf(page);
  if (!host || !/^https?:/i.test(page)) return false;
  return all || sites.some((s) => host === s || host.endsWith("." + s));
}

export const MIN_AUTO_SECONDS = 4;

/** Should a stream the page loaded be auto-downloaded? Not DRM, live, audio-only, tiny, or a part of another stream. */
export function autoWorthy(item) {
  if (item.hidden || item.drm || item.audio || item.live) return false;
  if (item.manifest && !item.inspected) return false;  // wait until we know it isn't DRM or live
  return !(item.duration != null && item.duration < MIN_AUTO_SECONDS);
}

// query parameters that change on every load (signatures, expiry times, tracking) and so say nothing about which video it is
const VOLATILE = /^(utm_[\w-]+|si|feature|pp|t|start|list|index|igsh|igshid|ref|ref_src|ref_url|s|fbclid|gclid|token|sig|signature|expires?|exp|e|hdnts|hdntl|hdnea|policy|key-pair-id|st|md5|hash|auth[\w-]*|x-amz-[\w-]+|_|ts|time|nonce|validfrom|validto|acl|hmac|cb|rnd|rand)$/i;

/** Same video, same key: used so each video is auto-downloaded only once, even when its link is re-signed. */
export function autoKey(url) {
  let u;
  try { u = new URL(url); } catch { return url; }
  const keep = [...u.searchParams].filter(([k]) => !VOLATILE.test(k)).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return siteOf(url) + u.pathname.replace(/\/+$/, "") + (keep.length ? "?" + new URLSearchParams(keep) : "");
}

export function label(item) {
  const parts = [item.kind];
  if (item.maxHeight) parts.push(`up to ${item.maxHeight}p`);
  if (item.duration) {
    const s = Math.round(item.duration), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    parts.push(h ? `${h}:${String(m).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}` : `${m}:${String(s % 60).padStart(2, "0")}`);
  }
  if (item.size && !item.manifest) parts.push(item.size >= 1 << 30 ? `${(item.size / (1 << 30)).toFixed(1)} GB` : `${(item.size / (1 << 20)).toFixed(item.size < 10 << 20 ? 1 : 0)} MB`);
  return parts.join(" · ");
}

/** A pick split for the offline queue: [what may be written to disk (chrome.storage.local), request headers].
 *  Authorization / X-... tokens captured with a video stay in memory only (chrome.storage.session), never on disk. */
export function pendingSplit(pick) {
  const { headers, ...safe } = pick || {};
  return [safe, headers && Object.keys(headers).length ? headers : null];
}
