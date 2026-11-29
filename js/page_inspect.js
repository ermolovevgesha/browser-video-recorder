(() => {
  const title = document.title || '';
  const url = window.location.href || '';
  const html = (document.documentElement && document.documentElement.outerHTML)
    ? document.documentElement.outerHTML.slice(0, 250000)
    : '';
  const htmlLower = html.toLowerCase();
  const bodyText = (document.body && document.body.innerText)
    ? document.body.innerText.slice(0, 15000)
    : '';
  const bodyLower = bodyText.toLowerCase();
  const bodyClass = (document.body && document.body.className)
    ? String(document.body.className).toLowerCase()
    : '';

  let hasMageCache = false;
  let hasShopifyLs = false;
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k === 'mage-cache-storage') hasMageCache = true;
      if (k && k.toLowerCase().includes('shopify')) hasShopifyLs = true;
    }
  } catch (_) {}

  const generatorMeta = document.querySelector('meta[name="generator"]');
  const generator = generatorMeta ? (generatorMeta.getAttribute('content') || '') : '';
  const generatorLower = generator.toLowerCase();

  const cfMarkers = [];
  const titleLower = title.toLowerCase();
  if (titleLower.includes('just a moment')) cfMarkers.push('title:Just a moment...');
  if (titleLower.includes('attention required')) cfMarkers.push('title:Attention Required');
  if (titleLower.includes('cloudflare') && (titleLower.includes('blocked') || titleLower.includes('attention') || titleLower.includes('access denied'))) {
    cfMarkers.push('title:Cloudflare block');
  }
  if (document.querySelector('#challenge-form')) cfMarkers.push('dom:#challenge-form');
  if (document.querySelector('#challenge-running')) cfMarkers.push('dom:#challenge-running');
  if (document.querySelector('#cf-challenge-running')) cfMarkers.push('dom:#cf-challenge-running');
  if (document.querySelector('.cf-browser-verification')) cfMarkers.push('dom:.cf-browser-verification');
  if (document.querySelector('iframe[src*="challenges.cloudflare.com"]')) cfMarkers.push('dom:cf-turnstile-iframe');
  if (bodyLower.includes('verify you are human') && bodyLower.includes('cloudflare')) {
    cfMarkers.push('text:Verify you are human (Cloudflare)');
  }
  if (bodyLower.includes('checking if the site connection is secure') && bodyLower.includes('cloudflare')) {
    cfMarkers.push('text:Cloudflare security check');
  }
  if (bodyLower.includes('sorry, you have been blocked') && bodyLower.includes('cloudflare')) {
    cfMarkers.push('text:Cloudflare blocked page');
  }

  const signals = {
    magento: [],
    shopify: [],
    woocommerce: [],
    shopware: [],
    jtl: [],
    prestashop: [],
    oxid: [],
  };

  if (hasMageCache) signals.magento.push('localStorage:mage-cache-storage');
  if (document.querySelector('script[type="text/x-magento-init"]')) signals.magento.push('script:text/x-magento-init');
  if (window.checkoutConfig) signals.magento.push('global:window.checkoutConfig');
  if (document.querySelector('input[name="form_key"]')) signals.magento.push('dom:input[name=form_key]');
  if (htmlLower.includes('magento_') || htmlLower.includes('mage/cookies') || htmlLower.includes('mage-cache-storage')) {
    signals.magento.push('html:magento-assets');
  }
  if (/\/static\/version\d+\/frontend\//i.test(html) || /\/static\/frontend\//i.test(html)) {
    signals.magento.push('html:static-frontend');
  }
  if (
    bodyClass.includes('cms-index-index') ||
    bodyClass.includes('catalog-product-view') ||
    bodyClass.includes('checkout-index-index') ||
    bodyClass.includes('catalog-category-view')
  ) {
    signals.magento.push('body:magento-layout-class');
  }
  if (generatorLower.includes('magento')) signals.magento.push('meta:generator:magento');

  if (typeof window.Shopify !== 'undefined' && window.Shopify !== null) signals.shopify.push('global:window.Shopify');
  if (hasShopifyLs) signals.shopify.push('localStorage:shopify');
  if (document.querySelector('meta[name="shopify-checkout-api-token"]')) signals.shopify.push('meta:shopify-checkout-api-token');
  if (htmlLower.includes('cdn.shopify.com') || htmlLower.includes('shopify.theme') || htmlLower.includes('/cart.js')) {
    signals.shopify.push('html:shopify-assets');
  }
  if (bodyLower.includes('powered by shopify')) signals.shopify.push('text:Powered by Shopify');

  if (typeof window.wc_cart_fragments_params !== 'undefined' || typeof window.woocommerce_params !== 'undefined') {
    signals.woocommerce.push('global:woocommerce');
  }
  if (htmlLower.includes('/wp-content/') && htmlLower.includes('woocommerce')) {
    signals.woocommerce.push('html:wp-content+woocommerce');
  } else if (htmlLower.includes('/wp-json/wc/')) {
    signals.woocommerce.push('html:wp-json/wc');
  } else if (bodyClass.includes('woocommerce')) {
    signals.woocommerce.push('body:woocommerce');
  }
  if (generatorLower.includes('woocommerce')) signals.woocommerce.push('meta:generator:woocommerce');

  if (typeof window.shopware !== 'undefined' && window.shopware !== null) signals.shopware.push('global:window.shopware');
  if (generatorLower.includes('shopware')) signals.shopware.push('meta:generator:shopware');
  if (htmlLower.includes('/bundles/storefront/') || htmlLower.includes('shopware')) {
    signals.shopware.push('html:shopware');
  }
  if (document.querySelector('meta[name="shopware-storefront-theme"]') || document.querySelector('.sw-cms-page')) {
    signals.shopware.push('dom:shopware');
  }

  if (typeof window.jtl !== 'undefined' && window.jtl !== null) signals.jtl.push('global:window.jtl');
  if (generatorLower.includes('jtl')) signals.jtl.push('meta:generator:jtl');
  if (/\bjtl-[a-z0-9_-]+/i.test(html) || htmlLower.includes('jtl-shop') || htmlLower.includes('templates/nova/')) {
    signals.jtl.push('html:jtl-artifacts');
  }

  if (typeof window.prestashop !== 'undefined' && window.prestashop !== null) signals.prestashop.push('global:window.prestashop');
  if (generatorLower.includes('prestashop')) signals.prestashop.push('meta:generator:prestashop');

  if (htmlLower.includes('oxbasket') || generatorLower.includes('oxid')) signals.oxid.push('html:oxid');

  return {
    url,
    title,
    generator,
    cfMarkers,
    signals,
    documentCookieNames: (document.cookie || '')
      .split(';')
      .map(s => s.trim().split('=')[0])
      .filter(Boolean),
  };
})()
