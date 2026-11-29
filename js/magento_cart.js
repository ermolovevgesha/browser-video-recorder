(() => {
  const raw = localStorage.getItem('mage-cache-storage');
  if (raw == null) return { found: false };
  try {
    const data = JSON.parse(raw);
    return { found: true, cart: (data && data.cart) ? data.cart : null };
  } catch (e) {
    return { found: true, parse_error: String(e), cart: null };
  }
})()
