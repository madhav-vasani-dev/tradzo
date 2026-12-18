/* Firebase Cloud Messaging service worker for Tradzo.
 *
 * Lives next to (not instead of) Angular's ngsw-worker.js: it is registered with its own
 * scope ('/firebase-cloud-messaging-push-scope') by PushService, so the two never collide.
 * The config below is the public web config (same values as app.config.ts).
 */
importScripts('https://www.gstatic.com/firebasejs/11.8.0/firebase-app-compat.js');
importScripts('https://www.gstatic.com/firebasejs/11.8.0/firebase-messaging-compat.js');

firebase.initializeApp({
  apiKey: 'AIzaSyBHMdQ54FCXSOhsZ47wQwvEKeWIAaZ7D7M',
  authDomain: 'algo-trading-a70a5.firebaseapp.com',
  projectId: 'algo-trading-a70a5',
  storageBucket: 'algo-trading-a70a5.firebasestorage.app',
  messagingSenderId: '43784514677',
  appId: '1:43784514677:web:3a60e51d4b1c907437dc3c',
});

// Messages carry a `notification` payload, so FCM displays them itself while the app is in
// the background. This handler only exists so the SDK is initialised in the worker.
firebase.messaging();

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const link = (data.FCM_MSG && data.FCM_MSG.data && data.FCM_MSG.data.link) || data.link || 'dashboard';
  // Registration scope is <app base>/firebase-cloud-messaging-push-scope; derive the app base from it.
  const base = self.registration.scope.replace(/firebase-cloud-messaging-push-scope\/?$/, '');
  const target = /^https?:/.test(link) ? link : new URL(link.replace(/^\//, ''), base).href;
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then((wins) => {
      for (const w of wins) {
        if (new URL(w.url).origin === self.location.origin && 'focus' in w) {
          w.navigate(target).catch(() => {});
          return w.focus();
        }
      }
      return clients.openWindow(target);
    })
  );
});
