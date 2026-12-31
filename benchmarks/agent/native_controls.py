"""Independent Rust and TypeScript solutions for validating the training ports.

Controller only. Parameters come from the checked public generator metadata.
Never use hidden inputs, expected answers, or Python subprocesses as an oracle.
"""
from __future__ import annotations

import json
from string import Template
import textwrap

from .programs import array_function


def exercise_reference(lang, name):
    """Return complete candidate source for the integer-array exercises."""
    rust = {
        "squareOfSum": "(1..=a[0]).sum::<i64>().pow(2)",
        "sumOfSquares": "(1..=a[0]).map(|x| x*x).sum()",
        "differenceOfSquares": "(1..=a[0]).sum::<i64>().pow(2) - (1..=a[0]).map(|x| x*x).sum::<i64>()",
        "eggCount": "a[0].count_ones() as i64",
        "leapYear": "i64::from(a[0]%400 == 0 || a[0]%4 == 0 && a[0]%100 != 0)",
        "isArmstrongNumber": """
            let s = a[0].to_string();
            let total: i64 = s.bytes().map(|d| ((d-b'0') as i64).pow(s.len() as u32)).sum();
            i64::from(total == a[0])""",
        "sum": "(1..a[0]).filter(|k| a[1..].iter().any(|&f| f != 0 && k%f == 0)).sum()",
        "steps": """
            let (mut n, mut k) = (a[0], 0);
            while n > 1 { n = if n%2 == 0 { n/2 } else { n*3+1 }; k+=1; }
            k""",
        "prime": """
            let mut count = 0;
            for x in 2.. {
                if (2..).take_while(|d| d*d <= x).all(|d| x%d != 0) { count+=1; }
                if count == a[0] { return x; }
            }
            unreachable!()""",
    }
    typescript = {
        "squareOfSum": "return (a[0]*(a[0]+1)/2)**2;",
        "sumOfSquares": "return a[0]*(a[0]+1)*(2*a[0]+1)/6;",
        "differenceOfSquares": "const n=a[0]; return (n*(n+1)/2)**2 - n*(n+1)*(2*n+1)/6;",
        "eggCount": "return a[0].toString(2).split('1').length-1;",
        "leapYear": "return +(a[0]%400 === 0 || a[0]%4 === 0 && a[0]%100 !== 0);",
        "isArmstrongNumber": """
            const s = String(a[0]);
            return +([...s].reduce((v,x) => v+Number(x)**s.length,0) === a[0]);""",
        "sum": """
            let result = 0;
            for (let i=1; i<a[0]; ++i) if (a.slice(1).some(f => f && i%f === 0)) result+=i;
            return result;""",
        "steps": """
            let n=a[0], k=0;
            while (n>1) { n = n%2 ? 3*n+1 : n/2; ++k; }
            return k;""",
        "prime": """
            let count=0;
            outer: for (let n=2;;++n) {
                for (let d=2; d*d<=n; ++d) if (n%d === 0) continue outer;
                if (++count === a[0]) return n;
            }""",
    }
    if name in {"isosceles", "scalene", "equilateral"}:
        comparison = {"isosceles": "<= 2", "scalene": "== 3", "equilateral": "== 1"}[name]
        rust[name] = ('let sides = a.iter().collect::<std::collections::HashSet<_>>();\n'
                      'i64::from(a.iter().sum::<i64>() > 2*a.iter().max().unwrap() && sides.len() '
                      + comparison + ')')
        typescript[name] = ('return +(a[0]+a[1]+a[2] > 2*Math.max(...a) && new Set(a).size '
                            + comparison + ');')
    body = (rust if lang == "rust" else typescript)[name]
    return array_function(lang, textwrap.dedent(body).strip().replace("\n", "\n    "))


_RUST = {
    "coin_change": """
        let mut d = vec![0i64; n+1];
        d[0] = 1;
        for c in $coins { for i in c..=n { d[i] = (d[i]+d[i-c])%$modulus; } }
        println!("{}",d[n]);""",
    "constrained_reachability": """
        let mut seen = vec![false; n+1];
        seen[1] = true;
        for _ in 0..n {
            for edge in a[2..].chunks(2) {
                for i in 0..2 {
                    let (u,v) = (edge[i] as usize,edge[1-i] as usize);
                    if seen[u] && v%$forbidden_modulus != $forbidden_residue { seen[v]=true; }
                }
            }
        }
        println!("{}",seen.iter().filter(|&&s|s).count()-1);""",
    "cyclic_string_transform": """
        let mut chars = w[0].as_bytes().to_vec();
        for (i,c) in chars.iter_mut().enumerate() {
            if (i+1)%$step == 0 { *c=b'a'+(*c-b'a'+$shift)%26; }
        }
        if $reverse { chars.reverse(); }
        println!("{}",String::from_utf8(chars).unwrap());""",
    "filtered_affine_sum": """
        let s: i64 = a[1..].iter().filter(|x|x.rem_euclid($divisor) == $residue)
            .map(|x|x*($a)+($b)).sum();
        println!("{}",s.rem_euclid($modulus));""",
    "frequency_rank": """
        let mut counts=std::collections::BTreeMap::new();
        for &x in &a[1..] { *counts.entry(x).or_insert(0)+=1; }
        let mut vals: Vec<_> = counts.into_iter().collect();
        vals.sort_by_key(|&(x,count)|(-count,if $tie_break == "smaller" { x } else { -x }));
        println!("{}",vals[vals.len().min($rank)-1].0);""",
    "grid_neighbor_count": """
        let coords: Vec<_> = (0..n*m).filter(|&i|g[i]==$target.as_bytes()[0]).collect();
        let count = coords.iter().filter(|&&i| {
            coords.iter().filter(|&&j|near(i,j)).count() >= $threshold
        }).count();
        println!("{}",count);""",
    "interval_union_points": """
        let mut points=std::collections::HashSet::new();
        for pair in a[1..].chunks(2) { points.extend(pair[0]-$padding..=pair[1]+$padding); }
        println!("{}",points.len());""",
    "overlapping_pattern_count": """
        let text: Vec<u8> = w[0].bytes().map(|c|b'a'+(c-b'a'+$text_caesar_shift)%26).collect();
        println!("{}",text.windows(w[1].len()).filter(|v|*v==w[1].as_bytes()).count());""",
    "range_affine_queries": """
        for q in a[2+n..].chunks(2) {
            let s: i64 = a[1+q[0] as usize..=1+q[1] as usize].iter().map(|x|x*($a)+($b)).sum();
            println!("{}",s.rem_euclid($modulus));
        }""",
    "transformed_lis": """
        let mut best = Vec::new();
        for x in &a[1..] {
            let v = (x*($a)+($b)).rem_euclid($modulus);
            let pos = best.partition_point(|&y|y<v || (y==v && $subsequence == "non-decreasing"));
            if pos==best.len() { best.push(v); } else { best[pos]=v; }
        }
        println!("{}",best.len());""",
    "weighted_grid_path": """
        let mut d=vec![999999; n*m];
        let pos=|c|g.iter().position(|&x|x==c).unwrap();
        d[pos(b'S')]=0;
        for _ in 0..n*m {
            for i in 0..n*m {
                for j in 0..n*m {
                    if g[j]!=b'#' && near(i,j) {
                        let cost=(g[j] as char).to_digit(10).unwrap_or(1) as i32;
                        d[j]=d[j].min(d[i]+cost);
                    }
                }
            }
        }
        let answer = d[pos(b'G')];
        println!("{}",if answer==999999 { -1 } else { answer });""",
    "window_extreme": """
        let windows=a[1..].windows($window).map(|w|w.iter().map(|x|x*($scale)+($offset)).sum::<i64>());
        println!("{}",if $extreme=="minimum" { windows.min() } else { windows.max() }.unwrap());""",
}

_TS = {
    "coin_change": """
        const d=Array(n+1).fill(0);
        d[0]=1;
        for (const c of $coins) for(let i=c;i<=n;i++) d[i]=(d[i]+d[i-c])%$modulus;
        console.log(d[n]);""",
    "constrained_reachability": """
        const reached=new Set([1]);
        for (let i=0;i<n;i++) {
            for (let k=2;k<a.length;k+=2) for (let j=0;j<=1;j++) {
                const u=a[k+j], v=a[k+1-j];
                if(reached.has(u) && v%$forbidden_modulus!==$forbidden_residue) reached.add(v);
            }
        }
        console.log(reached.size-1);""",
    "cyclic_string_transform": """
        const s=[...w[0]].map((c,i)=>(i+1)%$step ? c : shift(c,$shift));
        console.log(($reverse ? s.reverse() : s).join(''));""",
    "filtered_affine_sum": """
        const nums=a.slice(1).filter(x=>mod(x,$divisor)===$residue);
        console.log(mod(nums.reduce((s,x)=>s+x*($a)+($b),0),$modulus));""",
    "frequency_rank": """
        const counts=new Map<number, number>();
        for (const x of a.slice(1)) counts.set(x,(counts.get(x)??0)+1);
        const vals=[...counts.keys()].sort((x,y)=>counts.get(y)!-counts.get(x)! ||
            (String($tie_break)==="smaller" ? x-y : y-x));
        console.log(vals[Math.min($rank,vals.length)-1]);""",
    "grid_neighbor_count": """
        const ids=g.map((_: string,i: number)=>i).filter((i: number)=>g[i]===$target);
        console.log(ids.filter(i=>ids.filter(j=>near(i,j)).length >= $threshold).length);""",
    "interval_union_points": """
        const points=new Set<number>();
        for (let k=1;k<a.length;k+=2) for(let x=a[k]-$padding;x<=a[k+1]+$padding;x++) points.add(x);
        console.log(points.size);""",
    "overlapping_pattern_count": """
        const s=[...w[0]].map(c=>shift(c,$text_caesar_shift)).join('');
        console.log([...s].filter((_,i)=>s.startsWith(w[1],i)).length);""",
    "range_affine_queries": """
        for (let k=2+n;k<a.length;k+=2) {
            const values=a.slice(a[k]+1,a[k+1]+2);
            console.log(mod(values.reduce((s,x)=>s+x*($a)+($b),0),$modulus));
        }""",
    "transformed_lis": """
        const best:number[]=[];
        for(const x of a.slice(1)) {
            const v=mod(x*($a)+($b),$modulus);
            let i=0;
            while(i<best.length && (best[i]<v || best[i]===v && String($subsequence)==="non-decreasing")) i++;
            best[i]=v;
        }
        console.log(best.length);""",
    "weighted_grid_path": """
        const d=g.map(c=>c==='S'?0:Infinity);
        for(let k=0;k<g.length;k++) for(let i=0;i<g.length;i++) for(let j=0;j<g.length;j++) {
            if(g[j]!=='#' && near(i,j)) d[j]=Math.min(d[j],d[i]+(isNaN(+g[j])?1:+g[j]));
        }
        const answer=d[g.indexOf('G')];
        console.log(isFinite(answer)?answer:-1);""",
    "window_extreme": """
        const sums=[];
        for(let i=1;i+$window<=a.length;i++) {
            sums.push(a.slice(i,i+$window).reduce((s,x)=>s+x*($scale)+($offset),0));
        }
        console.log((String($extreme)==="minimum" ? Math.min : Math.max)(...sums));""",
}

_RUST_GRID = """
    let m = a[1] as usize;
    let g: Vec<u8> = w[2..].concat().into_bytes();
    let near = |i: usize, j: usize| {
        let (x,y) = ((i/m).abs_diff(j/m), (i%m).abs_diff(j%m));
        if $diagonal { x.max(y)==1 } else { x+y==1 }
    };
"""
_TS_GRID = """
    const m=a[1], g=[...w.slice(2).join('')];
    const near=(i:number,j:number)=>{
        const x=Math.abs(Math.floor(i/m)-Math.floor(j/m)), y=Math.abs(i%m-j%m);
        return $diagonal ? Math.max(x,y)===1 : x+y===1;
    };
"""


def io_reference(language, family, params):
    if language == "rust":
        header = """
            let input=std::io::read_to_string(std::io::stdin()).unwrap();
            let w:Vec<_>=input.split_whitespace().collect();
            let a:Vec<i64>=w.iter().map(|v|v.parse().unwrap_or(0)).collect();
            let n=a[0] as usize;
        """
        grid, solver = _RUST_GRID, _RUST[family]
    else:
        header = r"""
            const input:string=require('fs').readFileSync(0,'utf8');
            const w=input.trim().split(/\s+/), a=w.map(Number), n=a[0];
            const shift=(c:string,s:number)=>String.fromCharCode((c.charCodeAt(0)-97+s)%26+97);
            const mod=(x:number,p:number)=>((x%p)+p)%p;
        """
        grid, solver = _TS_GRID, _TS[family]
    sections = [header]
    if "diagonal" in params:
        sections.append(grid)
    sections.append(solver)
    source = "\n".join(textwrap.dedent(p).strip() for p in sections)
    source = Template(source).substitute({k: json.dumps(v) for k, v in params.items()}) + "\n"
    if language == "rust":
        source = "fn main() {\n" + textwrap.indent(source, "    ") + "}\n"
    return source
