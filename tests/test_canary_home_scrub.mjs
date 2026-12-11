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

  assert.deepEqual(scrubHome(report, home), report);
});
