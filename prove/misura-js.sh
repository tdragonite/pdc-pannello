# elenco di quello che non va: funzioni lunghe/intricate e righe oltre 200 caratteri
cd "${0:h}/../sorgenti/web/js"   # uso: zsh prove/misura-js.sh
for f in *.js; do awk -v f="$f" 'length($0)>200{n++} END{if(n)print f": "n" righe >200"}' "$f"; done
T=$(mktemp -d); { echo '(() => {'; cat *.js; echo '})();'; } > $T/tutto.js
E="npx --yes eslint"
echo 'export default [{files:["**/*.js"],languageOptions:{sourceType:"script"}}];' > $T/eslint.config.mjs
(cd $T && $=E -c eslint.config.mjs --rule 'complexity: [warn, 15]' --rule 'max-lines-per-function: [warn, {max: 50, IIFEs: false}]' --rule 'max-params: [warn, 7]' tutto.js)
rm -rf $T
