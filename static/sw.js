// Shows a notification when Jacky replies in chat, even if the site isn't open.
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data.json(); } catch (err) {}
  e.waitUntil(self.registration.showNotification(d.title || 'New message', {
    body: d.body || '', tag: 'chat', renotify: true, data: {url: d.url || '/'},
    icon: '/static/icon-192.png', badge: '/static/favicon-32.png'
  }));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(list => {
    for (const c of list) if ('focus' in c) return c.focus();
    return clients.openWindow((e.notification.data && e.notification.data.url) || '/');
  }));
});
