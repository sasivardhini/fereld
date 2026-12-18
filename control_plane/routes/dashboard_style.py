"""Styles shipped with the private dashboard; no external scripts or fonts."""

DASHBOARD_CSS = """
/* Local styles for the existing server-rendered dashboard. No runtime dependency. */
:root { color-scheme: light; --line: #e7e5e4; }
*, *::before, *::after { box-sizing: border-box; }
body { margin:0; color:#1c1917; background:#fafaf9; font: 14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif; }
h1,h2,h3,p,ol,pre { margin:0; }
button,input { font:inherit; color:inherit; }
button { cursor:pointer; border:0; padding:0; background:transparent; }
button:disabled { cursor:not-allowed; opacity:.6; }
a { color:inherit; }
table { width:100%; border-collapse:collapse; }
th,td { vertical-align:top; overflow-wrap:anywhere; }
th { font-weight:600; }
pre,code { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
pre { white-space:pre-wrap; overflow-wrap:anywhere; }
[hidden] { display:none!important; }
:focus-visible { outline:2px solid #0f4c81; outline-offset:3px; }
section[id] { scroll-margin-top:7rem; }
@media (max-width: 767px) { header { position:static!important; } section[id] { scroll-margin-top:1rem; } }
[class~="bg-amber-50"] { background-color:#fffbeb; }
[class~="bg-emerald-50"] { background-color:#ecfdf5; }
[class~="bg-emerald-600"] { background-color:#059669; }
[class~="bg-rose-50"] { background-color:#fff1f2; }
[class~="bg-stone-100"] { background-color:#f5f5f4; }
[class~="bg-stone-50"] { background-color:#fafaf9; }
[class~="bg-stone-900"] { background-color:#1c1917; }
[class~="bg-white"] { background-color:#fff; }
[class~="border"] { border:1px solid var(--line); }
[class~="border-amber-200"] { border-color:#fde68a; }
[class~="border-b"] { border-bottom:1px solid var(--line); }
[class~="border-emerald-200"] { border-color:#a7f3d0; }
[class~="border-l"] { border-left:1px solid var(--line); }
[class~="border-rose-200"] { border-color:#fecdd3; }
[class~="border-stone-200"] { border-color:#e7e5e4; }
[class~="border-stone-300"] { border-color:#d6d3d1; }
[class~="cursor-pointer"] { cursor:pointer; }
[class~="divide-y"] > * + * { border-top:1px solid var(--line); }
[class~="flex"] { display:flex; }
[class~="flex-1"] { flex:1 1 0%;min-width:0; }
[class~="flex-col"] { flex-direction:column; }
[class~="flex-wrap"] { flex-wrap:wrap; }
[class~="focus:border-stone-500"]:focus { border-color:#78716c; }
[class~="font-bold"] { font-weight:700; }
[class~="font-extrabold"] { font-weight:800; }
[class~="font-medium"] { font-weight:500; }
[class~="font-mono"] { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
[class~="font-normal"] { font-weight:400; }
[class~="font-sans"] { font-family:system-ui,sans-serif; }
[class~="font-semibold"] { font-weight:600; }
[class~="gap-1"] { gap:0.25rem; }
[class~="gap-1.5"] { gap:0.375rem; }
[class~="gap-2"] { gap:0.5rem; }
[class~="gap-3"] { gap:0.75rem; }
[class~="gap-4"] { gap:1rem; }
[class~="grid"] { display:grid; }
[class~="grid-cols-1"] { grid-template-columns:minmax(0,1fr); }
[class~="grid-cols-2"] { grid-template-columns:repeat(2,minmax(0,1fr)); }
[class~="h-1.5"] { height:0.375rem; }
[class~="h-40"] { height:10rem; }
[class~="h-8"] { height:2rem; }
[class~="hover:bg-rose-100"]:hover { background-color:#ffe4e6; }
[class~="hover:bg-stone-200"]:hover { background-color:#e7e5e4; }
[class~="hover:bg-stone-50"]:hover { background-color:#fafaf9; }
[class~="hover:bg-stone-700"]:hover { background-color:#44403c; }
[class~="hover:text-stone-900"]:hover { color:#1c1917; }
[class~="hover:underline"]:hover { text-decoration:underline; }
[class~="inline-block"] { display:inline-block; }
[class~="inline-flex"] { display:inline-flex; }
[class~="items-center"] { align-items:center; }
[class~="items-start"] { align-items:flex-start; }
[class~="justify-between"] { justify-content:space-between; }
[class~="justify-center"] { justify-content:center; }
[class~="list-decimal"] { list-style:decimal; }
[class~="max-w-7xl"] { max-width:80rem; }
[class~="min-h-screen"] { min-height:100vh; }
[class~="ml-1"] { margin-left:0.25rem; }
[class~="ml-1.5"] { margin-left:0.375rem; }
[class~="ml-5"] { margin-left:1.25rem; }
[class~="mr-1"] { margin-right:0.25rem; }
[class~="mr-1.5"] { margin-right:0.375rem; }
[class~="mt-1"] { margin-top:0.25rem; }
[class~="mt-2"] { margin-top:0.5rem; }
[class~="mt-3"] { margin-top:0.75rem; }
[class~="mx-auto"] { margin-inline:auto; }
[class~="overflow-hidden"] { overflow:hidden; }
[class~="overflow-x-auto"] { overflow-x:auto; }
[class~="overflow-y-auto"] { overflow-y:auto; }
[class~="p-2"] { padding:0.5rem; }
[class~="p-4"] { padding:1rem; }
[class~="p-5"] { padding:1.25rem; }
[class~="pb-3"] { padding-bottom:0.75rem; }
[class~="pl-4"] { padding-left:1rem; }
[class~="px-1"] { padding-inline:0.25rem; }
[class~="px-1.5"] { padding-inline:0.375rem; }
[class~="px-2"] { padding-inline:0.5rem; }
[class~="px-2.5"] { padding-inline:0.625rem; }
[class~="px-4"] { padding-inline:1rem; }
[class~="px-5"] { padding-inline:1.25rem; }
[class~="py-0.5"] { padding-block:0.125rem; }
[class~="py-1"] { padding-block:0.25rem; }
[class~="py-2"] { padding-block:0.5rem; }
[class~="py-3"] { padding-block:0.75rem; }
[class~="py-4"] { padding-block:1rem; }
[class~="py-6"] { padding-block:1.5rem; }
[class~="rounded"] { border-radius:.25rem; }
[class~="rounded-full"] { border-radius:999px; }
[class~="rounded-lg"] { border-radius:.5rem; }
[class~="rounded-md"] { border-radius:.375rem; }
[class~="rounded-xl"] { border-radius:.75rem; }
[class~="shadow-none"] { box-shadow:none; }
[class~="space-x-3"] > :not([hidden]) ~ :not([hidden]) { margin-left:0.75rem; }
[class~="space-x-4"] > :not([hidden]) ~ :not([hidden]) { margin-left:1rem; }
[class~="space-y-3"] > :not([hidden]) ~ :not([hidden]) { margin-top:0.75rem; }
[class~="space-y-4"] > :not([hidden]) ~ :not([hidden]) { margin-top:1rem; }
[class~="space-y-6"] > :not([hidden]) ~ :not([hidden]) { margin-top:1.5rem; }
[class~="sticky"] { position:sticky; }
[class~="text-2xl"] { font-size:1.5rem;line-height:2rem; }
[class~="text-3xl"] { font-size:1.875rem;line-height:2.25rem; }
[class~="text-[10px]"] { font-size:10px; }
[class~="text-[11px]"] { font-size:11px; }
[class~="text-amber-700"] { color:#92400e; }
[class~="text-center"] { text-align:center; }
[class~="text-emerald-700"] { color:#047857; }
[class~="text-left"] { text-align:left; }
[class~="text-lg"] { font-size:1.125rem;line-height:1.75rem; }
[class~="text-right"] { text-align:right; }
[class~="text-rose-700"] { color:#be123c; }
[class~="text-sm"] { font-size:.875rem;line-height:1.25rem; }
[class~="text-stone-400"] { color:#78716c; }
[class~="text-stone-500"] { color:#57534e; }
[class~="text-stone-600"] { color:#57534e; }
[class~="text-stone-700"] { color:#44403c; }
[class~="text-stone-900"] { color:#1c1917; }
[class~="text-white"] { color:#fff; }
[class~="text-xs"] { font-size:.75rem;line-height:1rem; }
[class~="top-0"] { top:0; }
[class~="tracking-tight"] { letter-spacing:-.025em; }
[class~="tracking-wider"] { letter-spacing:.05em; }
[class~="transition-colors"] { transition:background-color .15s,color .15s; }
[class~="underline"] { text-decoration:underline; }
[class~="uppercase"] { text-transform:uppercase; }
[class~="w-1.5"] { width:0.375rem; }
[class~="w-32"] { width:8rem;max-width:100%; }
[class~="w-8"] { width:2rem; }
[class~="w-full"] { width:100%; }
[class~="whitespace-pre-wrap"] { white-space:pre-wrap;overflow-wrap:anywhere; }
[class~="z-50"] { z-index:50; }
@media (min-width: 768px) {
  [class~="md:flex-row"] { flex-direction:row; }
  [class~="md:grid-cols-3"] { grid-template-columns:repeat(3,minmax(0,1fr)); }
  [class~="md:grid-cols-6"] { grid-template-columns:repeat(6,minmax(0,1fr)); }
  [class~="md:items-center"] { align-items:center; }
  [class~="md:p-6"] { padding:1.5rem; }
  [class~="md:px-6"] { padding-inline:1.5rem; }
}
"""
