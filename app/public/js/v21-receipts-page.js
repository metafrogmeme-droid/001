'use strict';
/**
 * /v21-receipts: fetches the receipts of the last days and draws them with
 * V21ReceiptsModel. A non-OK answer or an answer the model cannot read is an
 * error state: no day is drawn rather than days that look empty.
 */

(function () {
  var out = document.getElementById('receipts-out');

  function showError(message) {
    out.replaceChildren();
    var p = document.createElement('p');
    p.className = 'receipts-err';
    p.textContent = message;
    out.appendChild(p);
  }

  function render(doc) {
    var view = window.V21ReceiptsModel.readView(doc);
    out.innerHTML = window.V21ReceiptsModel.viewHtml(view);
  }

  fetch('/api/v21/receipts?days=7', {
    signal: AbortSignal.timeout(8000),
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
  })
    .then(function (res) {
      if (!res.ok) throw new Error('status ' + res.status);
      return res.json();
    })
    .then(render)
    .catch(function () {
      showError('The receipts could not be read just now, so none are shown. Please try again in a minute.');
    });
})();
