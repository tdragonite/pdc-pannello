// Service worker: serve solo alle notifiche push (nessuna cache, le pagine vengono sempre dal pannello).
self.addEventListener('push', ev => {
  const d = ev.data ? ev.data.json() : {};
  // il browser vuole una notifica visibile per ogni messaggio ricevuto
  ev.waitUntil(self.registration.showNotification(d.titolo || 'Pannello PdC', {body: d.testo || '', icon: '/icona.png', silent: !!d.muto}));
});

self.addEventListener('notificationclick', ev => {
  ev.notification.close();
  const url = new URL('/#/impostazioni/registro', self.location.origin).href;
  ev.waitUntil((async () => {
    const [aperta] = await self.clients.matchAll({type: 'window'});
    if (aperta) return (await aperta.focus()).navigate(url);
    return self.clients.openWindow(url);
  })());
});
