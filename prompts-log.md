# Prompt Log for `convert.py` and `normalize.py`

## Initial prompt

<!---BEGIN:PROMPT--->
Write scripts that convert MD to TeX. The target is still all.md:

**Output**: 

- *Deliverable*: a `preamble.tex` and a `main.tex`, along with generated PDF in a new `tex/` dir in workspace. No other build artifacts.
- *Script*: make reusable script directly in the workspace root
	- `normalize.py` that normalizes the MD source before conversion.
	- `convert.py`  that converts the normalized MD source. 

**Normalization Spec**:

Do some simple normalization:

- Strip `!` or `udst/` immediately after a list like `- ! ...` $\dashrightarrow$ `- ...`
- For **duplicate heading** names, add a prefix to distinguish them. For example, there're a `bar` under `foo`, which is the first-level heading, and another `bar` under another first-level heading `baz`, then rename them as `foo - bar` and `baz - bar` respectively.
- All `/^_{3,}\s*$/` should be replaced with `---`
- Convert all **Obsidian callouts** to the most similar GitHub Alerts. (just change that `[!...]`)
- Deal with Obsidian's anchor like `^8e378h`. Do as you will
- **NOTHING ELSE**. But you can suggest extra rules in chat in the final report.

**Conversion Spec**:

For overall format reference, refer to the implementation of `D:\__PRJ\uvprojx-Keil\2609-Sep__CDP-ERC\DOCS\.SRC\BOM.src.latex\` (outsides workspace, read-only). When conflicted with the ref, text below should prevail:

- **Size the image** with percentage based on actual size in the md, relative to the max line width `680`
- For **Callouts**, imitate GitHub Alert style. Make one for each type used. 
- For **link embeds**, just design a block that mimic the appearance of that in Obsidian with hyperref on img and the little grey link.
- Try to imitate how Obsidian handles the **code block syntax highlight** for each type of lang used.
- The **sixth-level headings** are called "*Points*" and should be implemented using the provided format ref's definition for it. They're not a valid "Heading" here.
- The **`<u>...</u>:`**, usually `<u>Example</u>:`, when converted, should keep its underline.
- The **links color** should be implemented as per the ref.
- For those match `/^>\s\*\*[^*]+\*\*(\([^\)]+\))?:\s.+$`, they are **"*Formatted citations*"**. You should replace them with that purple block specified in the provided ref.
- For **nested bullet list**, ref to GitHub's Markdown Preview page style.
- Use `article` document class. Sectioning level correspondence:
	- `\part` $\dashrightarrow$ `# H1`
	- `\section` $\dashrightarrow$ `# H2`
	- ...
- Make **TOC**. Note that the *Points* shouldn't appear there because they're not actually a section.

**PS**:

- Local `xelatex` program is available for PDF production; python is also ready.
- You don't need to ensure bidirectional conversion; just MD to TeX
- Ask if there's something that I haven't made clear of.
- No need for extensive tests. Scope is just this `all.md` file.
<!---END:PROMPT--->

## Follow-up prompt

<!---BEGIN:PROMPT--->
The production is overall good. The main issue with it is with the line vertical spacing:

- There should be a small blank line below every _Point_.
- Code blocks should be surrounded by blank lines
- Images should be surrounded by blank lines
- Tables should be surrounded by blank lines
- _Citation labels_, quote and Callouts should be surrounded by blank lines
- Link embeds should be surrounded by blank lines too

The "blank lines" I'm talking about here is not essentially a strict uniform line break or sth. They can be just `vspace`s with various heights that you see fit. BUT you should make them all adjustable and easy to adjust (tell me how to too).

Also, there's some problems with _Point_-related indentation:

- Every paragraph under a _Point_ should be indented
- Those match `/^\*[^\*]+\*:.+$/` are called _Subpoints_. They should be indented too.
- Do not touch the lists. They seem nice now.

You can refer to the provided ref material for indentation width.

And you should explain to me what's those HUGE card-preview blocks for and is it possible to prune them? And if not, put them, along with everything before Ln6038, into a `def.tex` (if possible)

Minor adjustments:

- I prefer to number the _Point_s like `P1`, `P2`, ... , `P322`.
- Images should be captioned with no title but number, like `Fig. 114`
- Tables should be captioned with no title but number like `Tab. 514`
- It seems that you didn't deal with the normal quotations. They should be formatted in a GitHub style -- grey text with thick vertical grey bar at the left
    - Prune the link embed text when too long. All link embeds should be of same height.
<!---END:PROMPT--->

## Add-ons

### Round 3

<!---BEGIN:PROMPT--->
I copy it into a new dir and it fails:

```sh
D:\__TEST\ts_tex>python convert.py
XeLaTeX pass 1
Traceback (most recent call last):
  File "D:\__TEST\ts_tex\convert.py", line 718, in <module>
    main()
  File "D:\__TEST\ts_tex\convert.py", line 702, in main
    compile_pdf(build, output)
  File "D:\__TEST\ts_tex\convert.py", line 659, in compile_pdf
    run_tex(args, output)
  File "D:\__TEST\ts_tex\convert.py", line 648, in run_tex
    raise RuntimeError(f"{Path(command[0]).name} failed:\n" + "\n".join(log.splitlines()[-35:]))
RuntimeError: xelatex failed:
This is XeTeX, Version 3.141592653-2.6-0.999998 (MiKTeX 26.5) (preloaded format=xelatex.fmt)
entering extended mode

(C:/Users/26328/AppData/Local/Temp/md-article-18b42cab49294ad9909177672041ee83/
main.tex
LaTeX2e <2025-11-01>
L3 programming layer <2026-04-28>

(C:/Users/26328/AppData/Local/Temp/md-article-18b42cab49294ad9909177672041ee83/
def.tex (D:\TeXs\MikTeX\tex/latex/base\article.cls
Document Class: article 2025/01/22 v1.4n Standard LaTeX document class
(D:\TeXs\MikTeX\tex/latex/base\size11.clo))

! LaTeX Error: File `preamble.tex' not found.

Type X to quit or <RETURN> to proceed,
or enter new name. (Default extension: tex)

Enter file name:
C:/Users/26328/AppData/Local/Temp/md-article-18b42cab49294ad9909177672041ee83/d
ef.tex:3: Emergency stop.
<read *>

l.3 \input{preamble.tex}
                        ^^M
No pages of output.
Transcript written on C:\Users\26328\AppData\Local\Temp\md-article-18b42cab4929
4ad9909177672041ee83\main.log.

D:\__TEST\ts_tex>
```
<!---END:PROMPT--->

### Round 4

now add this feature that automatically convert SVGs in the attachment folder into PNG. btw how to set the name for this "attachment" folder safely?

### Round 5

can you set the default name of the attachment dir to `img`?
