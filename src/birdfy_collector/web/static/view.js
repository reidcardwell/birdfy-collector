// The Keep button of the single photo view. It sends the same request as the grid's Keep and
// updates the button and the label in place.
(function () {
  var btn = document.getElementById("keep"), box = document.getElementById("message");
  var label = document.getElementById("keep-label"), hide = 0;

  function say(text, bad) {
    window.clearTimeout(hide);
    box.textContent = text;
    box.className = "message" + (bad ? " bad" : "");
    box.setAttribute("role", bad ? "alert" : "status");
    box.hidden = false;
    if (!bad) hide = window.setTimeout(function () { box.hidden = true; }, 6000);
  }

  box.addEventListener("click", function () { box.hidden = true; });

  btn.addEventListener("click", function () {
    var id = btn.dataset.photo;
    btn.disabled = true;
    window.pageFetch(btn.dataset.url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ photos: [Number(id)], keep: btn.dataset.kept !== "1" }),
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) throw new Error(data.message || "The request failed (" + resp.status + ").");
        return data;
      });
    }, function () {
      throw new Error("Could not reach the server. Nothing was changed.");
    }).then(function (d) {
      var s = (d.photos || {})[id];
      if (s) {
        btn.dataset.kept = s.kept ? "1" : "0";
        btn.textContent = s.expired ? "Expired" : (s.kept ? "Remove Keep" : "Keep");
        label.textContent = s.label;
      }
      btn.disabled = !!(s && s.expired);
      say(d.message);
    }, function (err) { btn.disabled = false; say(err.message, true); });
  });
})();
