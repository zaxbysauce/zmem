function escapeRegExp(value) {
  return value.replace(/[.*+?^|(){}[\]\\$]/g, "\\$&");
}

const PATH_PREFIX = String.raw`(^|[^A-Za-z0-9_./\\+-])`;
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

function replacePathToken(value, pattern) {
  return value.replace(pattern, (match, prefix, urlPrefix, root, offset, whole) => {
    urlPrefix = urlPrefix || "";
    const rootEnd = offset + prefix.length + urlPrefix.length + root.length;
    if (!hasPathSuffixBoundary(whole, rootEnd)) return match;
    const urlRootSlash = urlPrefix && root.startsWith("/") ? "/" : "";
    return prefix + urlPrefix + urlRootSlash + "<HOME>";
  });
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
    return pathTokenPattern(
      windowsPattern,
      "gi",
      uncHome ? "" : "[Ff][Ii][Ll][Ee]:\\/\\/\\/",
      uncHome ? String.raw`(^|[^A-Za-z0-9_./\\:+-])` : PATH_PREFIX,
    );
  }
  if (!homeDir.startsWith("/") || homeDir.startsWith("//")) return null;
  if (homeDir === "/") return POSIX_ROOT_HOME;
  homeDir = homeDir.replace(/\/+$/, "");
  return pathTokenPattern(
    escapeRegExp(homeDir),
    "g",
    "[Ff][Ii][Ll][Ee]:\\/\\/",
  );
}

// A filesystem-root home has no directory name to hide. Redact the
// entire local path token so descendants do not retain an absolute prefix.
const POSIX_ROOT_HOME = /(^|[^\w.\/\\:+-])([Ff][Ii][Ll][Ee]:\/\/)?\/(?!\/)[^\s"'()[\]{}<>,;!?|&=#]*/g;

const SHORT_PROFILE = pathTokenPattern(
  String.raw`[A-Za-z]:[\\/](?:Users|home)[\\/][A-Za-z0-9_-]+~[0-9]+`,
  "gi",
  "[Ff][Ii][Ll][Ee]:\\/\\/\\/",
);

function scrubReport(value, configuredHome) {
  if (typeof value === "string") {
    const scrubbed = configuredHome === POSIX_ROOT_HOME
      ? value.replace(POSIX_ROOT_HOME, (_match, prefix, url = "") =>
        prefix + (url ? url + "/" : "") + "<HOME>")
      : configuredHome ? replacePathToken(value, configuredHome) : value;
    return replacePathToken(scrubbed, SHORT_PROFILE);
  }
  if (Array.isArray(value)) return value.map((item) => scrubReport(item, configuredHome));
  if (value && typeof value === "object") {
    const scrubbed = {};
    for (const [key, item] of Object.entries(value)) {
      scrubbed[key] = scrubReport(item, configuredHome);
    }
    return scrubbed;
  }
  return value;
}

export function scrubHome(value, homeDir = process.env.USERPROFILE
  || process.env.HOME || "") {
  return scrubReport(value, homeMatcher(homeDir));
}
