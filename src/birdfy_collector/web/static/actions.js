// Keep, selection, corrections and the safety-stop button. Every change goes through
// pageFetch, updates the page in place, and shows an error when a request fails.
(function () {
  var box = document.getElementById("message");
  var selecting = false, hide = 0;

  // The message floats over the page (see .message) and never takes the focus: focusing it
  // scrolled the page back to the top after every Keep. An error stays until tapped.
  function say(text, bad) {
    window.clearTimeout(hide);
    box.textContent = text;
    box.className = "message" + (bad ? " bad" : "");
    box.setAttribute("role", bad ? "alert" : "status");
    box.hidden = false;
    if (!bad) hide = window.setTimeout(function () { box.hidden = true; }, 6000);
  }

  box.addEventListener("click", function () { box.hidden = true; });

  function post(path, payload) {
    return window.pageFetch("./actions/" + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) throw new Error(data.message || "The request failed (" + resp.status + ").");
        return data;
      });
    }, function () {
      throw new Error("Could not reach the server. Nothing was changed.");
    });
  }

  function fail(err) { say(err.message, true); }

  // --- Keep ---

  function paint(states) {
    Object.keys(states).forEach(function (id) {
      var li = document.querySelector('li[data-photo="' + id + '"]');
      if (!li) return;
      var s = states[id], tag = li.querySelector(".tag"), btn = li.querySelector(".keep-photo");
      li.dataset.kept = s.kept ? "1" : "0";
      tag.textContent = s.label;
      tag.classList.toggle("kept", s.kept);
      btn.textContent = s.expired ? "Expired" : (s.kept ? "Remove Keep" : "Keep");
      btn.disabled = !!s.expired;
    });
    document.querySelectorAll(".visit").forEach(function (visit) {
      var lis = visit.querySelectorAll("li[data-photo]");
      var all = lis.length > 0 && Array.prototype.every.call(lis, function (li) { return li.dataset.kept === "1"; });
      var kv = visit.querySelector(".keep-visit");
      if (kv.dataset.filtered === "1") all = false;
      kv.dataset.allKept = all ? "1" : "0";
      kv.textContent = all ? "Remove Keep from visit" : "Keep visit";
    });
  }

  function keep(payload) {
    return post("keep", payload).then(function (d) { paint(d.photos); say(d.message); }, fail);
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("button");
    if (!btn) return;
    var li = btn.closest("li[data-photo]"), visit = btn.closest(".visit");
    if (btn.classList.contains("keep-photo")) {
      keep({ photos: [Number(li.dataset.photo)], keep: li.dataset.kept !== "1" });
    } else if (btn.classList.contains("keep-visit")) {
      keep({ visit: Number(visit.dataset.visit), keep: btn.dataset.allKept !== "1" });
    }
  });

  // --- selection mode ---

  var toggle = document.getElementById("select-toggle"), bar = document.getElementById("selection");
  var count = document.getElementById("selected-count");

  function picked() {
    return Array.prototype.map.call(document.querySelectorAll(".pick:checked"), function (c) {
      return Number(c.closest("li").dataset.photo);
    });
  }

  function refresh() { count.textContent = picked().length + " selected"; }

  function mode(on) {
    selecting = on;
    toggle.setAttribute("aria-pressed", on ? "true" : "false");
    toggle.textContent = on ? "Done selecting" : "Select photos";
    bar.hidden = !on;
    document.body.classList.toggle("selecting", on);
    document.querySelectorAll(".pick").forEach(function (c) { c.hidden = !on; if (!on) c.checked = false; });
    refresh();
  }

  if (toggle) {
    toggle.addEventListener("click", function () { mode(!selecting); });
    document.addEventListener("change", function (e) { if (e.target.classList.contains("pick")) refresh(); });
    // While selecting, a tap on a photo picks it instead of opening it.
    document.addEventListener("click", function (e) {
      var link = e.target.closest(".thumbs a");
      if (!selecting || !link) return;
      e.preventDefault();
      var c = link.closest("li").querySelector(".pick");
      c.checked = !c.checked;
      refresh();
    });
    bar.addEventListener("click", function (e) {
      var kind = e.target.dataset.bulk;
      if (!kind) return;
      var ids = picked();
      if (!ids.length) return say("Choose at least one photo first.", true);
      if (ids.length > 500) return say("Choose at most 500 photos at a time.", true);
      keep({ photos: ids, keep: kind === "keep" });
    });
  }

  // --- corrections ---

  function shown(visit, d) {
    var line = visit.querySelector("header p:not(.original)");
    var feeder = line.textContent.split(" · ").slice(1).join(" · ");
    line.textContent = d.species + (feeder ? " · " + feeder : "");
    var orig = visit.querySelector(".original");
    orig.hidden = !d.corrected;
    if (d.original !== null) orig.querySelector("span").textContent = d.original;
    var note = visit.querySelector(".unsexed");  // written for the old answer
    if (note) note.hidden = true;
    say(d.message);
  }

  function correct(visit, payload) {
    payload.visit = Number(visit.dataset.visit);
    return post("correct", payload).then(function (d) { shown(visit, d); }, fail);
  }

  // --- AI ---

  function watch(visit) {
    window.setTimeout(function () {
      post("ai/status", { visit: Number(visit.dataset.visit) }).then(function (d) {
        if (d.state === "queued" || d.state === "running") watch(visit);
        else window.location.reload();
      }, fail);
    }, 3000);
  }

  document.querySelectorAll('.ai-box[data-busy="1"]').forEach(function (box) { watch(box.closest(".visit")); });

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("button");
    if (!btn) return;
    var visit = btn.closest(".visit");
    if (btn.classList.contains("ask-ai")) {
      post("ai/ask", { visit: Number(visit.dataset.visit) }).then(function (d) {
        say(d.message);
        btn.disabled = true;
        watch(visit);
      }, fail);
    } else if (btn.classList.contains("accept-ai")) {
      post("ai/accept", { visit: Number(visit.dataset.visit),
        check: Number(btn.closest(".ai-suggestion").dataset.check) }).then(function (d) {
        shown(visit, d);
        btn.replaceWith(document.createTextNode("Accepted."));
      }, fail);
    }
  });

  document.querySelectorAll(".ai-switch").forEach(function (box) {
    box.addEventListener("change", function () {
      post("ai/switch", { switch: box.dataset.switch, on: box.checked }).then(function (d) {
        say(d.message + " Reloading.");
        window.setTimeout(function () { window.location.reload(); }, 800);
      }, function (err) { box.checked = !box.checked; fail(err); });
    });
  });

  var aiTest = document.getElementById("ai-test");
  if (aiTest) {
    aiTest.addEventListener("click", function () {
      aiTest.disabled = true;
      say("Sending the sample picture to the AI provider…");
      post("ai/test", {}).then(function (d) { aiTest.disabled = false; say(d.message); },
        function (err) { aiTest.disabled = false; fail(err); });
    });
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("button");
    var form = btn && btn.closest(".correction");
    if (!form) return;
    var visit = form.closest(".visit");
    if (btn.classList.contains("add-row")) {
      var rows = form.querySelector(".rows");
      var copy = rows.firstElementChild.cloneNode(true);
      copy.querySelector("input").value = "";
      rows.appendChild(copy);
      copy.querySelector("input").focus();
    } else if (btn.classList.contains("not-bird")) {
      correct(visit, { mode: "not_bird" });
    } else if (btn.classList.contains("use-birdfy")) {
      correct(visit, { mode: "birdfy" });
    }
  });

  document.addEventListener("submit", function (e) {
    var form = e.target.closest(".correction");
    if (!form) return;
    e.preventDefault();
    var list = [];
    form.querySelectorAll(".row").forEach(function (row) {
      var name = row.querySelector("input").value.trim();
      if (name) list.push({ species: name, sex: row.querySelector("select").value });
    });
    if (!list.length) return say("Choose or type at least one species.", true);
    correct(form.closest(".visit"), { mode: "species", species: list });
  });

  // --- safety stop ---

  var del = document.getElementById("delete-expired");
  if (del) {
    del.addEventListener("click", function () {
      var n = Number(del.dataset.count);
      var ok = window.confirm("Delete " + n + " expired photos now? Unmarked photos are kept for " +
        del.dataset.days + " days. Kept photos are never deleted. This cannot be undone.");
      if (!ok) return;
      post("delete-expired", { count: n }).then(function (d) {
        say(d.message + " Reloading.");
        window.setTimeout(function () { window.location.reload(); }, 1500);
      }, fail);
    });
  }
})();
