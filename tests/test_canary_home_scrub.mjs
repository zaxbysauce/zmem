import assert from "node:assert/strict";
import test from "node:test";
import { scrubHome } from "../deepseek-plugin/report-scrub.mjs";

const slash = String.fromCharCode(92);
const userRoot = (drive, user) => drive + ":" + slash + "Users" + slash + user;

test("scrubs configured Windows homes across case and separator variants", () => {
  const home = userRoot("C", "Mixed");
  const windowsPath = ["c:", "users", "MiXeD", "AppData", "report.json"].join("/");
  assert.equal(
    scrubHome(windowsPath, home),
    "<HOME>/AppData/report.json",
  );
  const mixed = ["c:", "users"].join("/") + slash + "MiXeD/cache";
  assert.equal(scrubHome(mixed, home), "<HOME>/cache");
});

test("scrubs configured POSIX homes with case-sensitive matching", () => {
  const home = ["", "Users", "MiXeD"].join("/");
  const homePath = home + "/cache/report.json";
  const sibling = home + "2/cache/report.json";
  const caseVariant = home.toLowerCase() + "/cache/report.json";

  assert.equal(scrubHome(homePath, home), "<HOME>/cache/report.json");
  assert.equal(scrubHome(caseVariant, home), caseVariant);
  assert.equal(scrubHome(sibling, home), sibling);
  assert.equal(scrubHome(home + "/cache", home + "/"), "<HOME>/cache");
});

test("scrubs an explicitly configured UNC home and preserves unrelated UNC and URL paths", () => {
  const home = ["", "", "Server", "Share", "User"].join(slash);
  const mixedSeparatorHomePath = ["", "", "SERVER", "Share", "User", "cache"].join("/");
  const unrelatedUnc = ["", "", "other", "Share", "User", "cache"].join(slash);
  const remoteFileUrl = ["file:", "", "server", "Share", "User", "cache"].join("/");
  const browserUrl = ["https:", "", "server", "Share", "User", "cache"].join("/");

  assert.equal(scrubHome(mixedSeparatorHomePath, home), "<HOME>/cache");
  assert.equal(scrubHome(unrelatedUnc, home), unrelatedUnc);
  assert.equal(scrubHome(remoteFileUrl, home), remoteFileUrl);
  assert.equal(scrubHome(browserUrl, home), browserUrl);
});

test("scrubs descendants of POSIX root without matching URLs or UNC paths", () => {
  const absolutePath = ["", "Users", "alice", "cache"].join("/");
  const browserUrl = ["https:", "", "example.test", "Users", "alice"].join("/");
  const unc = ["", "", "server", "Users", "alice"].join("/");

  const localFileUrl = "file://" + absolutePath;
  assert.equal(scrubHome(absolutePath, "/"), "<HOME>");
  assert.equal(scrubHome(localFileUrl, "/"), "file:///<HOME>");
  assert.equal(scrubHome("path=[" + absolutePath + "]", "/"), "path=[<HOME>]");
  assert.equal(scrubHome(absolutePath, "////"), "<HOME>");
  assert.equal(scrubHome(browserUrl, "/"), browserUrl);
  const browserWithPath = browserUrl + "?path=" + absolutePath;
  assert.equal(scrubHome(browserWithPath, "/"), browserWithPath);
  assert.equal(scrubHome(unc, "/"), unc);
  assert.equal(scrubHome("relative/path", "/"), "relative/path");
});

test("scrubs local file URLs for configured and short Windows and POSIX homes", () => {
  const windowsHome = userRoot("C", "Mixed");
  const windowsUrl = ["file:", "", "", "c:", "Users", "Mixed", "cache"].join("/");
  const uppercaseWindowsUrl = ["FILE:", "", "", "C:", "Users", "MIXED", "cache"].join("/");
  const shortUrl = ["file:", "", "", "C:", "Users", "RUNNER~1", "cache"].join("/");
  const posixHome = ["", "Users", "MiXeD"].join("/");
  const posixUrl = ["file:", "", "", "Users", "MiXeD", "cache"].join("/");
  const encodedPosixHome = ["", "home", "Mixed? café"].join("/");
  const lowerEscapePosixUrl = [
    "file:", "", "", "home", "Mixed%3f%20caf%c3%A9", "cache",
  ].join("/");
  const literalCaseVariantPosixUrl = [
    "file:", "", "", "home", "mixed%3f%20caf%c3%A9", "cache",
  ].join("/");

  assert.equal(scrubHome(windowsUrl, windowsHome), "file:///<HOME>/cache");
  assert.equal(scrubHome(uppercaseWindowsUrl, windowsHome), "FILE:///<HOME>/cache");
  assert.equal(scrubHome(shortUrl, windowsHome), "file:///<HOME>/cache");
  assert.equal(scrubHome(posixUrl, posixHome), "file:///<HOME>/cache");
  assert.equal(
    scrubHome(lowerEscapePosixUrl, encodedPosixHome),
    "file:///<HOME>/cache",
  );
  assert.equal(
    scrubHome(literalCaseVariantPosixUrl, encodedPosixHome),
    literalCaseVariantPosixUrl,
  );
  assert.equal(
    scrubHome(
      ["file:", "", "", "home", "Mixed%25ab%20caf%C3%A9", "cache"]
        .join("/"),
      ["", "home", "Mixed%ab café"].join("/"),
    ),
    "file:///<HOME>/cache",
  );
  const browserUrl = ["https:", "", "example.test", "Users", "MiXeD", "cache"].join("/");
  const remoteFileUrl = ["file:", "", "server", "Users", "MiXeD", "cache"].join("/");
  assert.equal(scrubHome(browserUrl, posixHome), browserUrl);
  const browserWithShortPath = browserUrl + "?from=" + userRoot("C", "RUNNER~1");
  assert.equal(scrubHome(browserWithShortPath, windowsHome), browserWithShortPath);
  assert.equal(scrubHome(remoteFileUrl, posixHome), remoteFileUrl);
});

test("scrubs localhost file URLs and encoded configured homes only in local file URLs", () => {
  const windowsHome = userRoot("C", "Mixed Name#50%");
  const windowsEncodedName = encodeURIComponent("Mixed Name#50%");
  const windowsLocalhost = ["FiLe:", "", "LOCALHOST", "C:", "Users", windowsEncodedName, "cache"].join("/");
  const windowsEmptyAuthority = ["file:", "", "", "C:", "Users", windowsEncodedName, "cache"].join("/");
  const windowsEncodedSibling = ["file:", "", "", "C:", "Users", windowsEncodedName + "2", "cache"].join("/");
  const windowsEncodedOrdinary = ["", "Users", windowsEncodedName, "cache"].join("/");

  const posixHome = ["", "home", "Mixed Name#50%"].join("/");
  const posixEncodedName = encodeURIComponent("Mixed Name#50%");
  const posixLocalhost = ["file:", "", "localhost", "home", posixEncodedName, "cache"].join("/");
  const posixEmptyAuthority = ["file:", "", "", "home", posixEncodedName, "cache"].join("/");
  const posixRemote = ["file:", "", "server", "home", posixEncodedName, "cache"].join("/");
  const webUrl = ["https:", "", "example.test", "home", posixEncodedName, "cache"].join("/");

  assert.equal(scrubHome(windowsLocalhost, windowsHome), "FiLe://LOCALHOST/<HOME>/cache");
  assert.equal(scrubHome(windowsEmptyAuthority, windowsHome), "file:///<HOME>/cache");
  assert.equal(scrubHome(windowsEncodedSibling, windowsHome), windowsEncodedSibling);
  assert.equal(scrubHome(windowsEncodedOrdinary, windowsHome), windowsEncodedOrdinary);
  assert.equal(scrubHome(posixLocalhost, posixHome), "file://localhost/<HOME>/cache");
  assert.equal(scrubHome(posixEmptyAuthority, posixHome), "file:///<HOME>/cache");
  const shortLocalhost = ["file:", "", "localhost", "C:", "Users", "RUNNER~1", "cache"].join("/");
  assert.equal(scrubHome(shortLocalhost, windowsHome), "file://localhost/<HOME>/cache");
  const bareHome = ["", "home", "runner"].join("/");
  const plainLocalhost = "file://localhost" + bareHome + "/cache";
  assert.equal(scrubHome(plainLocalhost, bareHome), "file://localhost/<HOME>/cache");
  const embeddedFileUrl = webUrl + "?file=" + posixEmptyAuthority;
  assert.equal(scrubHome(embeddedFileUrl, posixHome), embeddedFileUrl);
  const punctuationHome = ["", "home", "Build #1; 25%?"].join("/");
  const canonicalFileUrl = ["file:", "", "", "home", "Build%20%231;%2025%25%3F", "cache"].join("/");
  assert.equal(scrubHome(canonicalFileUrl, punctuationHome), "file:///<HOME>/cache");
  assert.equal(scrubHome(posixRemote, posixHome), posixRemote);
  assert.equal(scrubHome(webUrl, posixHome), webUrl);
});

test("scrubs configured roots before config punctuation and escapes dollar signs", () => {
  const home = ["", "Users", "cash$test"].join("/");
  for (const suffix of ["=value", "|value", "&value", "#value"]) {
    assert.equal(scrubHome(home + suffix, home), "<HOME>" + suffix);
  }
  assert.equal(scrubHome(home + "/cache", home), "<HOME>/cache");

  const windowsHome = userRoot("C", "cash$test");
  assert.equal(
    scrubHome(windowsHome + slash + "cache", windowsHome),
    "<HOME>" + slash + "cache",
  );
});

test("scrubs configured Windows and POSIX paths embedded in non-URL messages", () => {
  const windowsHome = userRoot("C", "runneradmin");
  const posixHome = ["", "home", "runner"].join("/");
  const embeddedWindows = "prefix" + windowsHome + slash + "cache";
  const embeddedPosix = "error=" + posixHome + "/cache";
  const browserUrl = ["https:", "", "example.test", "C:", "Users", "runneradmin"].join("/");
  const remoteFileUrl = ["file:", "", "server", "home", "runner", "cache"].join("/");
  const unrelatedUnc = ["", "", "server", "home", "runner", "cache"].join("/");

  assert.equal(
    scrubHome(embeddedWindows, windowsHome),
    "prefix<HOME>" + slash + "cache",
  );
  assert.equal(scrubHome(embeddedPosix, posixHome), "error=<HOME>/cache");
  assert.equal(scrubHome(browserUrl, windowsHome), browserUrl);
  assert.equal(scrubHome(remoteFileUrl, posixHome), remoteFileUrl);
  assert.equal(scrubHome(unrelatedUnc, posixHome), unrelatedUnc);
});

test("scrubs a home field following a pipe-delimited URL or UNC field", () => {
  const home = ["", "home", "runner"].join("/");
  const url = "https://example.test/?keep=x&other=y";
  const unc = ["", "", "server", "share"].join("/");
  assert.equal(
    scrubHome("url=" + url + "|home=" + home + "/cache", home),
    "url=" + url + "|home=<HOME>/cache",
  );
  assert.equal(
    scrubHome("source=" + unc + "|home=" + home + "/cache", home),
    "source=" + unc + "|home=<HOME>/cache",
  );
});

test("scrubs path roots after brackets, braces, semicolons and angle brackets", () => {
  const home = userRoot("C", "runneradmin");
  const pairs = [["[", "]"], ["{", "}"], [";", ";"], ["<", ">"]];

  for (const [opening, closing] of pairs) {
    assert.equal(
      scrubHome(opening + home + closing, home),
      opening + "<HOME>" + closing,
    );
  }
  assert.equal(scrubHome(home + ",", home), "<HOME>,");
  assert.equal(scrubHome(home + ".", home), "<HOME>.");
  assert.equal(scrubHome(home + ".]", home), "<HOME>.]");
  assert.equal(scrubHome(home + ".backup", home), home + ".backup");
});

test("scrubs short aliases after punctuation and checks exact root boundaries", () => {
  const shortHome = userRoot("C", "RUNNER~1");
  const values = {
    wrapped: "[" + shortHome + "]",
    corrections_leg: {
      state: {
        storePathUsed: shortHome + slash + "AppData" + slash + "store.sqlite",
      },
    },
  };
  assert.deepEqual(scrubHome(values, userRoot("C", "runneradmin")), {
    wrapped: "[<HOME>]",
    corrections_leg: {
      state: {
        storePathUsed: "<HOME>" + slash + "AppData" + slash + "store.sqlite",
      },
    },
  });
});

test("preserves sibling paths, browser URLs, UNC paths and nested values", () => {
  const home = userRoot("C", "runneradmin");
  const browser = ["https:", "", "example.test", "Users", "runneradmin", "page"].join("/");
  const report = {
    sibling: home + "-backup" + slash + "store.sqlite",
    embedded: "prefix" + home + slash + "store.sqlite",
    browser,
    unc: [slash, slash, "server", "Users", "runneradmin"].join(slash),
    ordinary: ["C:", "Program Files", "zmem"].join(slash),
    enabled: true,
    nested: [null, { value: "unchanged" }],
  };

  assert.deepEqual(scrubHome(report, home), {
    ...report,
    embedded: "prefix<HOME>" + slash + "store.sqlite",
  });
});
