// Shows a notification for chat messages / new orders, even if the site isn't open.
// Skipped when the page is already open and in front of the person.
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data.json(); } catch (err) {}
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(list => {
    if (list.some(c => c.visibilityState === 'visible' && c.focused)) return;
    return self.registration.showNotification(d.title || 'New message', {
      body: d.body || '', tag: d.tag || 'chat', renotify: true, data: {url: d.url || '/'},
      icon: '/static/icon-192.png', badge: '/static/favicon-32.png'
    });
  }));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(list => {
    for (const c of list) if ('focus' in c && new URL(c.url).pathname === url) return c.focus();
    return clients.openWindow(url);
  }));
});
