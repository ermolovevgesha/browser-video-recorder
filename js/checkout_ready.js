() => {
  const mask = document.querySelector('.loading-mask, #checkout-loader');
  const visibleMask = mask && getComputedStyle(mask).display !== 'none' && getComputedStyle(mask).visibility !== 'hidden';
  return !visibleMask;
}
