/* Android app mode (2026-10-25).
   The Google Play app opens the portal full-screen at /dashboard?app=android.
   Google's payment rules: no buying plans, credits or top-ups inside the
   app, and no pointing people elsewhere to pay. So while in the app:
   - <html> gets class "in-app" (base.html hides every billing link/form),
   - cookie px_app=1 tells the server to answer /billing pages with
     app_no_payments.html instead.
   The app shares cookies with Chrome on the phone, so a normal Chrome tab
   (not full-screen) clears the cookie again and reloads a blocked page. */
/* iPhone app (2 Dec 2026). The PhiXtra iPhone app opens the portal in its
   own window and adds "PhiXtraApp/iOS" to the browser name. Same rules as
   Android (html.in-app, no payments) plus html.in-app-ios for the tab bar.
   window.pxNative talks to the app: phone alerts, Face ID lock, icon number.
   The app puts what it knows in window.__PX_NATIVE__ before the page runs:
   {push:'granted'|'denied'|'notDetermined', token, env, app, biometry}. */
(function () {
  var ios = /PhiXtraApp\/iOS/.test(navigator.userAgent || '');
  var h = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.phixtra;
  var waiting = {}, seq = 0;
  window.pxNative = {
    ios: !!(ios && h),
    state: function () { return window.__PX_NATIVE__ || {}; },
    send: function (msg) { try { if (h) h.postMessage(msg); } catch (e) {} },
    // Ask the app to do something and wait for its answer.
    ask: function (type, data) {
      return new Promise(function (resolve) {
        if (!h) return resolve({});
        var id = 'a' + (++seq);
        waiting[id] = resolve;
        window.pxNative.send({type: type, id: id, data: data || {}});
        setTimeout(function () { if (waiting[id]) { delete waiting[id]; resolve({timeout: true}); } }, 60000);
      });
    }
  };
  // The app answers here.
  window.pxNativeReply = function (id, result) {
    var r = waiting[id]; delete waiting[id];
    if (result && result.state) window.__PX_NATIVE__ = result.state;
    if (r) r(result || {});
  };
  if (ios) {
    document.documentElement.classList.add('in-app', 'in-app-ios');
    if (!/(^|;\s*)px_app=1/.test(document.cookie)) document.cookie = 'px_app=1; path=/; SameSite=Lax; Secure';
    if (!/(^|;\s*)px_ios=1/.test(document.cookie)) document.cookie = 'px_ios=1; path=/; SameSite=Lax; Secure';
  }
})();

(function () {
  if (window.pxNative && window.pxNative.ios) return;   // iPhone app: done above
  try {
    var full = window.matchMedia('(display-mode: standalone)').matches;
    var opened = /[?&]app=android(&|$)/.test(location.search) ||
                 document.referrer.indexOf('android-app://') === 0;
    if (opened && full) sessionStorage.setItem('pxApp', '1');
    var inApp = full && sessionStorage.getItem('pxApp') === '1';
    var hasCookie = /(^|;\s*)px_app=1/.test(document.cookie);
    if (inApp) {
      document.documentElement.classList.add('in-app');
      if (!hasCookie) document.cookie = 'px_app=1; path=/; SameSite=Lax; Secure';
    } else if (hasCookie) {
      document.cookie = 'px_app=; path=/; Max-Age=0; SameSite=Lax; Secure';
      if (document.documentElement.getAttribute('data-app-blocked') === '1') location.reload();
    }
  } catch (e) {}
})();
