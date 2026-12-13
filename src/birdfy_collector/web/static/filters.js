// Apply a filter as soon as it changes; the Apply button still works without JavaScript.
document.querySelectorAll(".filters select, .filters input").forEach(function (field) {
  field.addEventListener("change", function () { field.form.submit(); });
});
