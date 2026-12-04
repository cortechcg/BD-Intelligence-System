/* Submit feedback for the server-rendered Data search, with a no-JS fallback. */
(function () {
  var form = document.getElementById("data-search-form");
  var loading = document.getElementById("data-search-loading");
  var submit = form && form.querySelector("[data-search-submit]");
  if (!form || !loading || !submit) return;

  form.addEventListener("submit", function () {
    form.setAttribute("aria-busy", "true");
    loading.hidden = false;
    submit.disabled = true;
    submit.textContent = "Searching…";
  });

  window.addEventListener("pageshow", function () {
    form.removeAttribute("aria-busy");
    loading.hidden = true;
    submit.disabled = false;
    submit.textContent = "Search";
  });
})();
