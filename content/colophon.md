+++
title = 'colophon'
description = 'How 6lynx.github.io is built.'
+++

- **stack:** static html + css built with [hugo](https://gohugo.io/), deployed on github pages.
- **javascript:** 0 bytes, enforced by `content-security-policy: script-src 'none'` with a build-time sha-256 hash on the inlined stylesheet.
- **theming:** follows os preference via css `light-dark()`. manual overrides use `:has(#dark:target)` / `:has(#light:target)` and carry state across links in the url hash — no cookies, no `localStorage`.
- **weight:** per-page inlined css, inline svg icons & favicon, system monospace fonts, zero-js `<link rel="prefetch">`. every page is under 14 kb uncompressed (~4.5 kb gzipped) in 1 http request.
- **formats:** one source file builds this page, a printable `@media print` resume, a plain-text manpage ([/cv.txt](/cv.txt)), and json resume ([/cv.json](/cv.json)).
- **privacy:** no analytics, no third-party requests, `referrer: no-referrer`.
- **verification:** ci builds the site twice to prove bit-for-bit reproducibility, enforces the performance & zero-js contract, and publishes [/status/](/status/) and [/SHA256SUMS](/SHA256SUMS) with github build provenance attestation.
