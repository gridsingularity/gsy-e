window.MathJax = {
  tex: {
    tags: 'ams',
    inlineMath: [["\\(", "\\)"]],
    displayMath: [["\\[", "\\]"]],
    processEscapes: true,
    processEnvironments: true
  },
  chtml: {
    // Fonts are self-hosted next to the vendored MathJax build
    fontURL: new URL("vendor/mathjax-3.2.2/fonts/woff-v2", document.currentScript.src).href
  },
  options: {
    ignoreHtmlClass: ".*|",
    processHtmlClass: "arithmatex"
  }
};

document$.subscribe(() => {
  MathJax.typesetPromise()
})
