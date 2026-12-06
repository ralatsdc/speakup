// Feedback page: keep unsaved typing from being lost.
//
// Each textarea saves itself through HTMX (typing pauses, or leaving the box).
// This script tracks which boxes have text the server hasn't confirmed, warns
// before the page is closed with any, and lets "Review & send" wait for the
// saves to finish so the review page sees what was just typed.
(function () {
    var areas = document.querySelectorAll("textarea[data-feedback]");

    function statusFor(area) {
        return document.getElementById("fb-status-" + area.dataset.role);
    }
    function dirty() {
        return Array.prototype.filter.call(areas, function (a) {
            return a.dataset.dirty;
        });
    }

    areas.forEach(function (area) {
        area.addEventListener("input", function () {
            area.dataset.dirty = "1";
            statusFor(area).innerHTML = '<span class="text-muted">Saving…</span>';
        });
    });

    // Remember what each request carried, so typing during a save isn't
    // mistaken for saved text.
    document.body.addEventListener("htmx:configRequest", function (e) {
        var el = e.detail.elt;
        if (el.matches && el.matches("textarea[data-feedback]")) {
            el.dataset.sent = el.value;
        }
    });
    document.body.addEventListener("htmx:afterRequest", function (e) {
        var el = e.detail.elt;
        if (!el.matches || !el.matches("textarea[data-feedback]")) { return; }
        if (e.detail.successful) {
            if (el.value === el.dataset.sent) { delete el.dataset.dirty; }
        } else {
            statusFor(el).innerHTML =
                '<span class="text-danger">Not saved. Check your connection, then keep typing to retry.</span>';
        }
    });

    window.addEventListener("beforeunload", function (e) {
        if (dirty().length) {
            e.preventDefault();
            e.returnValue = "";
        }
    });

    // Leaving through "Review & send": save anything pending first.
    document.querySelectorAll(".js-flush-nav").forEach(function (link) {
        link.addEventListener("click", function (e) {
            if (!dirty().length) { return; }
            e.preventDefault();
            var href = link.href, waited = 0;
            dirty().forEach(function (a) { htmx.trigger(a, "change"); });
            var timer = setInterval(function () {
                waited += 150;
                if (!dirty().length) {
                    clearInterval(timer);
                    window.location.href = href;
                } else if (waited >= 8000) {
                    clearInterval(timer);   // stay here; the box shows the error
                }
            }, 150);
        });
    });
})();
