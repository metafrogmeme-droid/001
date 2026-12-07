'use strict';
/**
 * /pricing: fetches the bot's price list and draws it with PricingModel.
 * A non-OK answer or an answer the model cannot read is an error state: no
 * price is shown rather than a guessed one.
 */

(function () {
  var out = document.getElementById('pricing-out');

  function showError(message) {
    out.replaceChildren();
    var p = document.createElement('p');
    p.className = 'pricing-err';
    p.textContent = message;
    out.appendChild(p);
  }

  function render(doc) {
    var list = window.PricingModel.readPriceList(doc);
    out.innerHTML = window.PricingModel.listHtml(list);
  }

  fetch('/api/pricing', {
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
      showError('The price list could not be read just now, so no price is shown. Please try again in a minute.');
    });
})();
