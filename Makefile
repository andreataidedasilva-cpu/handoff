# demo/ is the single source of truth for the visual demo.
# docs/ is the GitHub Pages publish folder (Pages only serves / or /docs
# from a branch); it is a synced copy — never edit docs/ by hand.
.PHONY: sync-demo test demo benchmark

sync-demo:
	mkdir -p docs
	cp demo/index.html demo/data.js demo/data.json docs/
	touch docs/.nojekyll

test:
	python3 -m unittest discover -s tests -v

demo:
	python3 -m handoff.demo

benchmark:
	python3 -m handoff.benchmark
