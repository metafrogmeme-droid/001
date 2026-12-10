'use strict';
/**
 * /pricing: two sections, each read from the server and each optional.
 *
 * The bot's Telegram Stars price list (GET /api/pricing, PricingModel), and
 * the website's Pro by card (GET /api/billing/plan, BillingModel). Each route
 * is behind its own switch and answers 404 while it is off: a 404 leaves its
 * section out. Any other non-OK answer, or one a model cannot read, is that
 * section's error state: no price is shown rather than a guessed one.
 */

(function () {
  var out = document.getElementById('pricing-out');
  var card = document.getElementById('billing-out');

  function showError(el, message) {
    el.replaceChildren();
    var p = document.createElement('p');
    p.className = 'pricing-err';
    p.textContent = message;
    el.appendChild(p);
  }

  // A 404 is a section whose switch is off: null, and the section is left out.
  function readAnswer(res) {
    if (res.status === 404) return null;
    if (!res.ok) throw new Error('status ' + res.status);
    return res.json();
  }

  function render(doc) {
    if (doc === null) { out.replaceChildren(); return; }
    var list = window.PricingModel.readPriceList(doc);
    out.innerHTML = window.PricingModel.listHtml(list);
  }

  fetch('/api/pricing', {
    signal: AbortSignal.timeout(8000),
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
  })
    .then(readAnswer)
    .then(render)
    .catch(function () {
      showError(out, 'The price list could not be read just now, so no price is shown. Please try again in a minute.');
    });

  function say(text) {
    var msg = document.getElementById('billing-msg');
    if (msg) msg.textContent = text;
  }

  function subscribe(button) {
    button.disabled = true;
    fetch('/api/billing/checkout', {
      method: 'POST',
      signal: AbortSignal.timeout(15000),
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: '{}',
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (body) {
        if (res.ok && body && typeof body.url === 'string' && body.url.indexOf('https://') === 0) {
          window.location.assign(body.url);
          return;
        }
        say(window.BillingModel.checkoutMessage(res.status, body));
        button.disabled = false;
      });
    }).catch(function () {
      say(window.BillingModel.checkoutMessage(0, null));
      button.disabled = false;
    });
  }

  fetch('/api/billing/plan', {
    signal: AbortSignal.timeout(8000),
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
  })
    .then(readAnswer)
    .then(function (doc) {
      if (doc === null) { card.replaceChildren(); return; }
      var notice = window.BillingModel.returnNotice(window.location.search);
      card.innerHTML = window.BillingModel.planHtml(window.BillingModel.readPlan(doc));
      if (notice) {
        var p = document.createElement('p');
        p.className = 'pricing-open';
        p.setAttribute('role', 'status');
        p.textContent = notice;
        card.prepend(p);
      }
      var button = document.getElementById('billing-subscribe');
      if (button) button.addEventListener('click', function () { subscribe(button); });
    })
    .catch(function () {
      showError(card, 'The card plan could not be read just now, so no price is shown. Please try again in a minute.');
    });
})();
