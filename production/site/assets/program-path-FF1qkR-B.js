function a(t){let r=2166136261;for(const e of t.external_key)r=Math.imul(r^e.charCodeAt(0),16777619);return`/programs/${t.code.replace(/[^\w.-]/g,"-")}-${(r>>>0).toString(36)}`}export{a as p};
