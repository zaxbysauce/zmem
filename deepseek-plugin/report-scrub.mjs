function escapeRegExp(value) {
  return value.replace(/[.*+?^|(){}[\]\\]/g, "\\$&");
}

const PATH_PREFIX = String.raw`(^|[^A-Za-z0-9_./\\+-])`;
const PATH_CLOSING_PUNCTUATION = new Set([
  ")", "]", "}", ">", ";", ",", ":", "'", '"', "!", "?",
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

function pathTokenPattern(root, flags) {
  return new RegExp(PATH_PREFIX + "(" + root + ")", flags);
}

function replacePathToken(value, pattern) {
  return value.replace(pattern, (match, prefix, root, offset, whole) => {
    const rootEnd = offset + prefix.length + root.length;
    if (!hasPathSuffixBoundary(whole, rootEnd)) return match;
    return prefix + "<HOME>";
  });
}

function windowsHomePattern(homeDir) {
  const match = /^([A-Za-z]):[\\/](.*)$/.exec(homeDir);
  if (!match) return null;

  const components = match[2].split(/[\\/]+/).filter(Boolean);
  if (components.length === 0) return null;
  const separator = String.raw`[\\/]`;
  return escapeRegExp(match[1] + ":") + separator + components
    .map(escapeRegExp)
    .join(separator);
}

function homeMatcher(homeDir) {
  if (!homeDir) return null;
  const windowsPattern = windowsHomePattern(homeDir);
  if (windowsPattern) return pathTokenPattern(windowsPattern, "gi");
  if (!homeDir.startsWith("/") || homeDir.startsWith("//")) return null;
  return pathTokenPattern(escapeRegExp(homeDir), "g");
}

const SHORT_PROFILE = pathTokenPattern(
  String.raw`[A-Za-z]:[\\/](?:Users|home)[\\/][A-Za-z0-9_-]+~[0-9]+`,
  "gi",
);

function scrubReport(value, configuredHome) {
  if (typeof value === "string") {
    const scrubbed = configuredHome ? replacePathToken(value, configuredHome) : value;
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
