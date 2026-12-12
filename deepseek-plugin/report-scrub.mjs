function escapeRegExp(value) {
  return value.replace(/[.*+?^|(){}[\]\\$]/g, "\\$&");
}

const PATH_PREFIX = String.raw`(^|[^A-Za-z0-9_./\\+-])`;
const EMBEDDED_PATH_PREFIX = "()";
const LOCAL_FILE_URL = "[Ff][Ii][Ll][Ee]://(?:[Ll][Oo][Cc][Aa][Ll][Hh][Oo][Ss][Tt])?";
const LOCAL_FILE_URL_START = new RegExp("^" + LOCAL_FILE_URL + "/");
const NON_LOCAL_URL = /[A-Za-z][A-Za-z0-9+.-]*:\/\/(?!\/)[^\s"'<>|]*/g;
const PROTECTED_URL_OR_UNC = /[A-Za-z][A-Za-z0-9+.-]*:\/\/(?!\/)[^\s"'<>|]*|(?<![:/\\])(?:\\\\|\/\/)[^\s"'<>|]*/g;
const PATH_CLOSING_PUNCTUATION = new Set([
  ")", "]", "}", ">", ";", ",", ":", "'", '"', "!", "?", "=", "|", "&", "#",
]);

function hasPathSuffixBoundary(value, end) {
  const next = value[end];
  if (next === undefined || next === "/" || next === "\\" || /\s/.test(next)
      || PATH_CLOSING_PUNCTUATION.has(next)) {
    return true;
  }
  if (next !== ".") return false;

  const afterPeriod = value[end + 1];
  return afterPeriod === undefined || /\s/.test(afterPeriod)
    || PATH_CLOSING_PUNCTUATION.has(afterPeriod);
}

function pathTokenPattern(root, flags, localFileUrl = "", prefix = PATH_PREFIX) {
  return new RegExp(prefix + "(" + localFileUrl + ")?(" + root + ")", flags);
}

function requiredFileUrlPathPattern(root, flags, localFileUrl) {
  return new RegExp(PATH_PREFIX + "(" + localFileUrl + ")(" + root + ")", flags);
}

function replacePathToken(value, pattern) {
  return value.replace(pattern, (match, prefix, urlPrefix, root, offset, whole) => {
    urlPrefix = urlPrefix || "";
    const rootEnd = offset + prefix.length + urlPrefix.length + root.length;
    if (!hasPathSuffixBoundary(whole, rootEnd)) return match;
    const urlRootSlash = urlPrefix && root.startsWith("/") ? "/" : "";
    return prefix + urlPrefix + urlRootSlash + "<HOME>";
  });
}

function replaceLocalPaths(value, pattern) {
  const redact = pattern === POSIX_ROOT_HOME
    ? (text) => text.replace(POSIX_ROOT_HOME, (_match, prefix, url = "") =>
      prefix + (url ? url + "/" : "") + "<HOME>")
    : (text) => replacePathToken(text, pattern);
  let result = "";
  let cursor = 0;
  const protectedTokens = pattern.isUncHome ? NON_LOCAL_URL : PROTECTED_URL_OR_UNC;
  for (const match of value.matchAll(protectedTokens)) {
    if (LOCAL_FILE_URL_START.test(match[0])) continue;
    result += redact(value.slice(cursor, match.index));
    result += match[0];
    cursor = match.index + match[0].length;
  }
  return result + redact(value.slice(cursor));
}

function windowsHomePattern(homeDir) {
  const driveMatch = /^([A-Za-z]):[\\/](.*)$/.exec(homeDir);
  const uncMatch = /^[\\/]{2}(.+)$/.exec(homeDir);
  if (!driveMatch && !uncMatch) return null;

  const components = (driveMatch ? driveMatch[2] : uncMatch[1])
    .split(/[\\/]+/).filter(Boolean);
  if (components.length === 0) return null;
  const separator = String.raw`[\\/]`;
  const root = driveMatch
    ? escapeRegExp(driveMatch[1] + ":") + separator
    : String.raw`(?:\\\\|//)`;
  return root + components
    .map(escapeRegExp)
    .join(separator);
}

function homeMatcher(homeDir) {
  if (!homeDir) return null;
  const windowsPattern = windowsHomePattern(homeDir);
  if (windowsPattern) {
    const uncHome = /^[\\/]{2}/.test(homeDir);
    const matcher = pathTokenPattern(
      windowsPattern,
      "gi",
      uncHome ? ""
        : LOCAL_FILE_URL + "/",
      uncHome ? String.raw`(^|[^A-Za-z0-9_./\\:+-])`
        : EMBEDDED_PATH_PREFIX,
    );
    if (uncHome) matcher.isUncHome = true;
    return matcher;
  }
  if (/^\/+$/u.test(homeDir)) return POSIX_ROOT_HOME;
  if (!homeDir.startsWith("/") || homeDir.startsWith("//")) return null;
  homeDir = homeDir.replace(/\/+$/, "");
  return pathTokenPattern(
    escapeRegExp(homeDir),
    "g",
    LOCAL_FILE_URL,
    EMBEDDED_PATH_PREFIX,
  );
}

function encodeFileUrlComponent(component) {
  // URI path punctuation such as ";" stays literal. Query and fragment
  // separators in a configured filesystem name belong in the encoded path.
  return encodeURI(component)
    .replaceAll("#", "%23")
    .replaceAll("?", "%3F");
}

function caseInsensitivePercentEscapes(value) {
  return value.replace(/%([0-9A-F]{2})/g, (_, byte) => {
    const insensitiveByte = [...byte].map((character) =>
      /[A-F]/.test(character)
        ? `[${character.toLowerCase()}${character}]`
        : character,
    ).join("");
    return `%${insensitiveByte}`;
  });
}

function encodedFileUrlHomeMatcher(homeDir) {
  const windows = /^([A-Za-z]):[\\/](.*)$/.exec(homeDir);
  if (windows) {
    const components = windows[2].split(/[\\/]+/).filter(Boolean);
    const root = escapeRegExp(windows[1] + ":") + "/" + components
      .map((component) => escapeRegExp(encodeFileUrlComponent(component)))
      .join("/");
    return requiredFileUrlPathPattern(
      root,
      "gi",
      LOCAL_FILE_URL + "/",
    );
  }

  if (!homeDir.startsWith("/") || /^\/+$/u.test(homeDir) || homeDir.startsWith("//")) {
    return null;
  }
  const normalizedHome = homeDir.replace(/\/+$/, "");
  const components = normalizedHome.split("/").filter(Boolean);
  const root = "/" + components
    .map((component) => caseInsensitivePercentEscapes(
      escapeRegExp(encodeFileUrlComponent(component)),
    ))
    .join("/");
  return requiredFileUrlPathPattern(
    root,
    "g",
    LOCAL_FILE_URL,
  );
}

// A filesystem-root home has no directory name to hide. Redact the
// entire local path token so descendants do not retain an absolute prefix.
const POSIX_ROOT_HOME = /(^|[^\w.\/\\:+-])([Ff][Ii][Ll][Ee]:\/\/(?:[Ll][Oo][Cc][Aa][Ll][Hh][Oo][Ss][Tt])?)?\/(?!\/)[^\s"'()[\]{}<>,;!?|&=#]*/g;

const SHORT_PROFILE = pathTokenPattern(
  String.raw`[A-Za-z]:[\\/](?:Users|home)[\\/][A-Za-z0-9_-]+~[0-9]+`,
  "gi",
  LOCAL_FILE_URL + "/",
);

function scrubReport(value, homeMatchers) {
  if (typeof value === "string") {
    const { configuredHome, encodedHome } = homeMatchers;
    const scrubbed = configuredHome ? replaceLocalPaths(value, configuredHome) : value;
    const encodedScrubbed = encodedHome
      ? replaceLocalPaths(scrubbed, encodedHome)
      : scrubbed;
    return replaceLocalPaths(encodedScrubbed, SHORT_PROFILE);
  }
  if (Array.isArray(value)) return value.map((item) => scrubReport(item, homeMatchers));
  if (value && typeof value === "object") {
    const scrubbed = {};
    for (const [key, item] of Object.entries(value)) {
      scrubbed[key] = scrubReport(item, homeMatchers);
    }
    return scrubbed;
  }
  return value;
}

export function scrubHome(value, homeDir = process.env.USERPROFILE
  || process.env.HOME || "") {
  return scrubReport(value, {
    configuredHome: homeMatcher(homeDir),
    encodedHome: encodedFileUrlHomeMatcher(homeDir),
  });
}
