// Behind Home Assistant's ingress the page proves it sent a write by returning this token.
// Pages use pageFetch for any write; it adds the token header.
(function () {
  var meta = document.querySelector('meta[name="page-token"]');
  window.pageFetch = function (url, options) {
    options = options || {};
    options.headers = Object.assign({}, options.headers);
    if (meta) options.headers["X-Page-Token"] = meta.content;
    return fetch(url, options);
  };
})();
