// Network-only: the desk is live state, so nothing is cached. The worker
// exists so the page qualifies for home-screen install.
self.addEventListener("fetch", () => {});
