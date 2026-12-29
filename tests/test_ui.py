import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed for the browser-script check")
def test_catalog_search_filters_artists_and_titles_and_handles_empty_results():
    script = Path(__file__).resolve().parents[1] / "accession/static/app.js"
    check = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const script = fs.readFileSync(process.argv[1], "utf8");
let onInput;
const search = {value: "morning", addEventListener: (name, callback) => {
  assert.equal(name, "input"); onInput = callback;
}};
const cards = ["Echo Artist Morning Light", "Northern Artist Evening Blue"]
  .map(search => ({dataset: {search}, hidden: false}));
const count = {textContent: ""};
const empty = {hidden: true};
const nodes = {"#library-search": search, "#library-count": count, "#library-no-results": empty};
vm.runInNewContext(script, {document: {querySelector: selector => nodes[selector], querySelectorAll: () => cards}});
assert.deepEqual(cards.map(card => !card.hidden), [true, false]);
const cases = [[" ECHO ", [true, false]], ["evening", [false, true]],
  ["missing", [false, false]], ["", [true, true]]];
for (const [query, visible] of cases) {
  search.value = query;
  onInput();
  assert.deepEqual(cards.map(card => !card.hidden), visible);
  assert.equal(count.textContent, `${visible.filter(Boolean).length} of 2 items`);
  assert.equal(empty.hidden, visible.some(Boolean));
}
vm.runInNewContext(script, {document: {querySelector: () => null}});
"""
    subprocess.run([shutil.which("node"), "-e", check, str(script)], check=True, capture_output=True, text=True)
