"""Exercise the production renderer against actual DOMTokenList in headless Chrome."""
import os
from pathlib import Path
import subprocess
import shutil

from test_temp import managed_temp_dir

root = Path(__file__).resolve().parents[1]
source = (root / "src/ui/js/model-detail.js").read_text(encoding="utf8")


def renderer(name):
    start = source.index("  function " + name + "(")
    return source[start:source.index("\n  }", start) + 4]


page = """<!doctype html><meta charset=utf-8><style>.hidden{display:none}</style>
<div class="hidden" id="hint">deferred</div><button id="one"></button><button id="many"></button><script>
const dom={tmDeferredIndex:hint, tmBuildLayerIndexBtn:one, tmBuildMissingIndexesBtn:many};
const state={health:{rhino_online:true},layerIndexBusy:false};
""" + renderer("getSelectedTrackedVersion") + renderer("renderLayerIndexButtons") + """
const dense={version_id:"v1",layer_index_deferred:true};
const detail={status:{versions:[dense,{version_id:"v2",has_layer_index:true}]}};
function check(id,visible) {
  state.selectedVersionId=id;
  renderLayerIndexButtons(detail);
  for (const el of [hint,one]) if ((getComputedStyle(el).display!=="none")!==visible)
    throw new Error(id+" "+el.id);
}
check("v1",true); check("v1",true); check("v2",false); check("v1",true);
dense.expired=true; check("v1",false); delete dense.expired;
dense.has_layer_index=true; check("v1",false); check("v1",false);
if (getComputedStyle(many).display!=="none") throw new Error("bulk button");
document.body.dataset.result="pass";
</script>"""
browser = os.environ.get("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome") or (
    "C:/Program Files/Google/Chrome/Application/chrome.exe")
with managed_temp_dir("deferred-browser") as folder:
    html = folder / "test.html"
    html.write_text(page, encoding="utf8")
    result = subprocess.run([browser, "--headless", "--disable-gpu", "--no-first-run",
                             "--disable-background-networking", "--user-data-dir=" + str(folder / "profile"),
                             "--dump-dom", html.as_uri()], capture_output=True, timeout=45, check=True)
    assert b'<body data-result="pass">' in result.stdout, (result.stdout[:400], result.stderr[-500:])
    print("PASS Chrome DOM: first, repeat, switch, return, expired, rebuilt, repeat")
