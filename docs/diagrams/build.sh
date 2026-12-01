#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf 'build.sh: %s\n' "$1" >&2
    exit 1
}

script_dir="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
source_path=''
output_dir=''
pdf_width=''
png_width=''
dpi=''
png_options=(-png -singlefile)

while (( $# > 0 )); do
    case "$1" in
        -h|--help)
            cat <<'EOF'
Usage: docs/diagrams/build.sh [options] [SOURCE.tex]

Build a PDF and PNG named after a single-page pdfLaTeX document.
The default source is docs/diagrams/offline-distribution.tex.
Existing files with the same output names are replaced.

  --output-dir DIR    Output directory. Default is build/ beside the source.
  --pdf-width LENGTH  PDF page width in pt, mm, cm, or in. Example value 18cm.
  --png-width PX      PNG width in pixels. Mutually exclusive with --dpi.
  --dpi DPI           PNG resolution in dots per inch. Default is 300.
  --transparent      Make the PNG page background transparent.
  -h, --help          Show this help.

Both formats preserve the diagram's aspect ratio. The PDF uses the source
page size by default. The PNG has a white background by default.
Requires latexmk, pdfLaTeX, Poppler (pdfinfo and pdftocairo), and flock.
The default source requires TikZ and standalone. PDF resizing requires standalone.
EOF
            exit 0 ;;
        --output-dir|--pdf-width|--png-width|--dpi)
            [[ $# -ge 2 && -n $2 && $2 != --* ]] || fail "Missing value for $1"
            case "$1" in
                --output-dir) output_dir=$2 ;;
                --pdf-width) pdf_width=$2 ;;
                --png-width) png_width=$2 ;;
                --dpi) dpi=$2 ;;
            esac
            shift 2 ;;
        --transparent) png_options+=(-transp); shift ;;
        --) shift; break ;;
        -*) fail "Unknown option $1. See --help." ;;
        *)
            [[ -z $source_path && -n $1 ]] || fail 'Expected one .tex source.'
            source_path=$1
            shift ;;
    esac
done
if (( $# > 0 )); then
    [[ $# -eq 1 && -z $source_path && -n $1 ]] || fail 'Expected one .tex source.'
    source_path=$1
fi

source_path="${source_path:-$script_dir/offline-distribution.tex}"
source_name="${source_path##*/}"
[[ $source_name == ?*.tex && -f $source_path && -r $source_path ]] \
    || fail "Expected a readable .tex file at $source_path"
source_dir="$(CDPATH= cd -- "$(dirname -- "$source_path")" && pwd -P)"
diagram_name="${source_name%.tex}"
output_dir="${output_dir:-$source_dir/build}"

if [[ -n $pdf_width ]]; then
    [[ $pdf_width =~ ^([0-9]+([.][0-9]+)?|[.][0-9]+)(pt|mm|cm|in)$ && $pdf_width =~ [1-9] ]] \
        || fail 'PDF width must be a positive length in pt, mm, cm, or in.'
fi
[[ -z $png_width || -z $dpi ]] || fail 'Use either --png-width or --dpi.'
if [[ -n $png_width ]]; then
    [[ $png_width =~ ^[1-9][0-9]{0,9}$ ]] && (( png_width <= 2147483647 )) \
        || fail 'PNG width must be a positive 32-bit integer.'
    png_options+=(-scale-to-x "$png_width" -scale-to-y -1)
else
    [[ -z $dpi || $dpi =~ ^[1-9][0-9]*$ ]] || fail 'DPI must be a positive integer.'
    png_options+=(-r "${dpi:-300}")
fi

for dependency in latexmk pdflatex pdfinfo pdftocairo flock; do
    command -v "$dependency" >/dev/null || fail "Required command $dependency is missing."
done

mkdir -p -- "$output_dir"
output_dir="$(CDPATH= cd -- "$output_dir" && pwd -P)"
work_dir="$(mktemp -d -- "$output_dir/.build.XXXXXXXX")"
trap 'rm -rf -- "$work_dir"' EXIT

compile_latex() {
    if ! latexmk -norc -pdf '-pdflatex=pdflatex -no-shell-escape %O %S' \
        -interaction=nonstopmode -halt-on-error -file-line-error -outdir="$2" \
        "$1" >"$work_dir/latexmk.stdout" 2>&1; then
        cat "$work_dir/latexmk.stdout" >&2
        return 1
    fi
}

(cd -- "$source_dir" && compile_latex "./$source_name" "$work_dir")
pdf_path="$work_dir/$diagram_name.pdf"
page_count="$(LC_ALL=C pdfinfo "$pdf_path" | awk '$1 == "Pages:" {print $2}')"
[[ $page_count == 1 ]] || fail "Expected one PDF page, got $page_count."
if [[ -n $pdf_width ]]; then
    resize_dir="$work_dir/resize"
    mkdir -- "$resize_dir"
    ln -s -- "$pdf_path" "$resize_dir/source.pdf"
    cat >"$resize_dir/resized.tex" <<EOF
\documentclass[border=0pt]{standalone}
\usepackage{graphicx}
\begin{document}
\includegraphics[width=$pdf_width]{source.pdf}
\end{document}
EOF
    (cd -- "$resize_dir" && compile_latex resized.tex "$resize_dir")
    pdf_path="$resize_dir/resized.pdf"
fi

pdftocairo "${png_options[@]}" "$pdf_path" "$work_dir/diagram"
[[ -s $work_dir/diagram.png ]] || fail 'Poppler produced no PNG.'

pdf_output="$output_dir/$diagram_name.pdf"
png_output="$output_dir/$diagram_name.png"
(
    flock -x 9
    [[ ! -d $pdf_output && ! -d $png_output ]] || fail 'A diagram output path is a directory.'
    mv -fT -- "$pdf_path" "$pdf_output"
    mv -fT -- "$work_dir/diagram.png" "$png_output"
) 9<"$output_dir"
printf '%s\n' "$pdf_output" "$png_output"
