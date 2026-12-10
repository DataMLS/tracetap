# VHS tape: DataMLS-styled light editorial terminal video of the live tracetap FPGA demo.
# Render with: vhs examples/fpga-demo/demo.tape

Output examples/fpga-demo/tracetap-fpga-demo.mp4

Set Shell "bash"
Set FontFamily "JetBrains Mono"
Set FontSize 17
Set Width 1440
Set Height 860
Set Padding 36
Set LineHeight 1.25
Set WindowBar Colorful
Set BorderRadius 14
Set TypingSpeed 35ms
Set Theme { "name": "DataMLS Light", "black": "#0F172A", "red": "#B42318", "green": "#067647", "yellow": "#B54708", "blue": "#4F46E5", "magenta": "#6D28D9", "cyan": "#0284C7", "white": "#F1F5F9", "brightBlack": "#64748B", "brightRed": "#D92D20", "brightGreen": "#17B26A", "brightYellow": "#F79009", "brightBlue": "#6366F1", "brightMagenta": "#818CF8", "brightCyan": "#0EA5E9", "brightWhite": "#FFFFFF", "background": "#FFFFFF", "foreground": "#0F172A", "selectionBackground": "#EEF2FF", "cursor": "#4F46E5" }

Hide
Type "export PS1='\[\e[38;2;79;70;229m\]❯\[\e[0m\] '"
Enter
Type "clear"
Enter
Sleep 400ms
Show

Type "# Live FPGA timing-closure session -> Harbor RL task -> 3-tier QA"
Enter
Sleep 700ms

Type "./examples/fpga-demo/demo.sh"
Enter
Sleep 24s

Sleep 3s
