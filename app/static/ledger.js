(function () {
  var rows = document.querySelector('.rows');
  if (!rows) return;

  var top = Number(rows.dataset.top || 0);
  var timer = null;

  function clock(value) {
    if (!value) return '';
    var at = value.indexOf('T');
    if (at < 0) at = value.indexOf(' ');
    return at < 0 ? value : value.slice(at + 1, at + 6);
  }

  function escape(value) {
    var node = document.createElement('div');
    node.textContent = value == null ? '' : String(value);
    return node.innerHTML;
  }

  function rowFor(entry) {
    var article = document.createElement('article');
    var verdict = entry.verdict === 'grant' ? 'grant' : 'deny';
    var score = typeof entry.score === 'number' ? entry.score.toFixed(1) : '';
    article.className = 'row new';
    article.innerHTML =
      '<div class="row-time mono dim">' + escape(clock(entry.created_at)) + '</div>' +
      '<div class="row-body">' +
      '<div class="row-who mono">' + escape(entry.public_label) + '</div>' +
      '<p class="row-why">' + escape(entry.reason) + '</p>' +
      '</div>' +
      '<div class="row-verdict">' +
      '<span class="chip chip-' + verdict + '">' + (verdict === 'grant' ? 'granted' : 'declined') + '</span>' +
      '<span class="mono dim score">' + escape(score) + '</span>' +
      '</div>';
    return article;
  }

  function counters(stats) {
    if (!stats) return;
    Object.keys(stats).forEach(function (key) {
      var node = document.querySelector('[data-stat="' + key + '"]');
      if (node) node.textContent = stats[key];
    });
  }

  function tick() {
    if (document.hidden) return;
    fetch('/ledger.json?since=' + top, { cache: 'no-store' })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (!data) return;
        counters(data.stats);
        if (!data.entries || !data.entries.length) return;
        data.entries.forEach(function (entry) {
          if (entry.id > top) top = entry.id;
          rows.insertBefore(rowFor(entry), rows.firstChild);
        });
      })
      .catch(function () {});
  }

  timer = window.setInterval(tick, 3000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) tick();
  });
  tick();
})();
