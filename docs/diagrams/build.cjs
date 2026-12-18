const fs=require('fs');let h=fs.readFileSync('architecture-platforms.tpl.html','utf8');
h=h.replace(/\{\{([a-z0-9-]+)\}\}/g,(m,n)=>fs.readFileSync(`node_modules/@tabler/icons/icons/outline/${n}.svg`,'utf8').replace(/width="24"|height="24"/g,'').replace(/class="[^"]*"/,''));
fs.writeFileSync('architecture-platforms.html',h);
