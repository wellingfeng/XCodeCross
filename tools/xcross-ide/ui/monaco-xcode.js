/**
 * Xcode 26.6 Default Dark & Light Monaco Themes + Custom Apple Language Grammars
 * (Objective-C / Objective-C++, Metal Shading Language, xcconfig, pbxproj)
 * Calibrated 1:1 with macOS 26.5 Xcode 26.6 + macOS overlay scrollbar tokens.
 */
(function (global) {
  function registerXcodeLanguagesAndThemes(monaco) {
    // 1. Metal Shading Language (.metal)
    if (!monaco.languages.getLanguages().some((l) => l.id === 'metal')) {
      monaco.languages.register({ id: 'metal', extensions: ['.metal'], aliases: ['Metal', 'MSL'] });
      monaco.languages.setMonarchTokensProvider('metal', {
        defaultToken: '',
        tokenPostfix: '.metal',
        keywords: [
          'vertex', 'fragment', 'kernel', 'constant', 'device', 'thread', 'threadgroup',
          'threadgroup_imageblock', 'object_data', 'ray_data', 'visible', 'intersection',
          'struct', 'class', 'enum', 'union', 'typedef', 'using', 'namespace', 'template', 'typename',
          'const', 'constexpr', 'static', 'inline', 'extern', 'volatile', 'auto', 'register',
          'if', 'else', 'for', 'while', 'do', 'switch', 'case', 'default', 'break', 'continue', 'return',
          'true', 'false', 'nullptr', 'sizeof', 'discard_fragment', 'operator', 'public', 'private', 'protected',
        ],
        types: [
          'void', 'bool', 'char', 'uchar', 'short', 'ushort', 'int', 'uint', 'long', 'ulong', 'size_t',
          'half', 'half2', 'half3', 'half4', 'half2x2', 'half3x3', 'half4x4',
          'float', 'float2', 'float3', 'float4', 'float2x2', 'float3x3', 'float4x4',
          'packed_float2', 'packed_float3', 'packed_float4', 'packed_half2', 'packed_half3', 'packed_half4',
          'int2', 'int3', 'int4', 'uint2', 'uint3', 'uint4', 'short2', 'short3', 'short4', 'ushort2', 'ushort3', 'ushort4',
          'bool2', 'bool3', 'bool4', 'char2', 'char3', 'char4', 'uchar2', 'uchar3', 'uchar4',
          'texture1d', 'texture2d', 'texture2d_array', 'texture3d', 'texturecube', 'texturecube_array',
          'depth2d', 'depth2d_array', 'depthcube', 'sampler', 'access', 'metal', 'simd',
        ],
        builtins: [
          'normalize', 'dot', 'cross', 'length', 'distance', 'reflect', 'refract', 'clamp', 'saturate',
          'mix', 'lerp', 'min', 'max', 'abs', 'pow', 'sqrt', 'rsqrt', 'exp', 'exp2', 'log', 'log2',
          'sin', 'cos', 'tan', 'asin', 'acos', 'atan', 'atan2', 'floor', 'ceil', 'fract', 'step', 'smoothstep',
          'sample', 'read', 'write', 'gather', 'sample_compare', 'get_width', 'get_height',
          'threadgroup_barrier', 'simdgroup_barrier', 'atomic_fetch_add_explicit',
        ],
        tokenizer: {
          root: [
            [/^\s*#\s*[a-zA-Z_]\w*/, 'keyword.directive'],
            [/\[\[[^\]]+\]\]/, 'annotation'],
            [/[a-zA-Z_]\w*/, {
              cases: {
                '@keywords': 'keyword',
                '@types': 'type.identifier',
                '@builtins': 'support.function',
                '^AAPL[A-Za-z0-9_]*$': 'type.project',
                '^MTL[A-Za-z0-9_]*$': 'type.system',
                '@default': 'identifier',
              },
            }],
            { include: '@whitespace' },
            [/[{}()\[\]]/, '@brackets'],
            [/0[xX][0-9a-fA-F]+[uUlL]*/, 'number.hex'],
            [/\d*\.\d+([eE][\-+]?\d+)?[fFhH]?/, 'number.float'],
            [/\d+[uUlLfFhH]*/, 'number'],
            [/"([^"\\]|\\.)*$/, 'string.invalid'],
            [/"/, 'string', '@string'],
            [/<[A-Za-z0-9_./+-]+>/, 'string'],
          ],
          whitespace: [
            [/[ \t\r\n]+/, 'white'],
            [/\/\*/, 'comment', '@comment'],
            [/\/\/.*$/, 'comment'],
          ],
          comment: [
            [/[^\/*]+/, 'comment'],
            [/\*\//, 'comment', '@pop'],
            [/[\/*]/, 'comment'],
          ],
          string: [
            [/[^\\"]+/, 'string'],
            [/\\./, 'string.escape'],
            [/"/, 'string', '@pop'],
          ],
        },
      });
    }

    // 2. Objective-C / Objective-C++ tokenizer matching Xcode 26.6 colors
    for (const langId of ['objective-c', 'objective-cpp']) {
      if (!monaco.languages.getLanguages().some((l) => l.id === langId)) {
        monaco.languages.register({ id: langId });
      }
      monaco.languages.setMonarchTokensProvider(langId, {
        defaultToken: '',
        tokenPostfix: '.objc',
        keywords: [
          'auto', 'break', 'case', 'char', 'const', 'continue', 'default', 'do', 'double',
          'else', 'enum', 'extern', 'float', 'for', 'goto', 'if', 'inline', 'int', 'long',
          'register', 'restrict', 'return', 'short', 'signed', 'sizeof', 'static', 'struct',
          'switch', 'typedef', 'union', 'unsigned', 'void', 'volatile', 'while',
          'BOOL', 'YES', 'NO', 'nil', 'Nil', 'NULL', 'id', 'Class', 'SEL', 'IMP', 'instancetype',
          'self', 'super', 'in', 'out', 'inout', 'bycopy', 'byref', 'oneway',
          '__strong', '__weak', '__unsafe_unretained', '__autoreleasing', '__block', '__bridge',
          'nullable', 'nonnull', '_Nullable', '_Nonnull', 'class', 'namespace', 'template',
          'typename', 'public', 'private', 'protected', 'virtual', 'override', 'nullptr', 'true', 'false', 'new', 'delete', 'this',
        ],
        objcDirectives: [
          '@interface', '@implementation', '@protocol', '@end', '@property', '@synthesize',
          '@dynamic', '@class', '@import', '@selector', '@encode', '@defs', '@synchronized',
          '@autoreleasepool', '@try', '@catch', '@finally', '@throw', '@public', '@private',
          '@protected', '@package', '@optional', '@required', '@available', '@compatibility_alias',
        ],
        tokenizer: {
          root: [
            [/^\s*#\s*(?:import|include|define|undef|ifdef|ifndef|if|elif|else|endif|pragma|warning|error)\b/, 'keyword.directive'],
            [/@[a-zA-Z_]\w*/, {
              cases: {
                '@objcDirectives': 'keyword',
                '@default': 'keyword',
              },
            }],
            [/@"([^"\\]|\\.)*"/, 'string'],
            [/"([^"\\]|\\.)*"/, 'string'],
            [/<[A-Za-z0-9_./+-]+\.[A-Za-z0-9]+>/, 'string'],
            [/'([^'\\]|\\.)'/, 'string'],
            [/[a-zA-Z_]\w*/, {
              cases: {
                '@keywords': 'keyword',
                '^(NS|UI|CG|CF|CA|CI|CL|CM|CV|AV|SK|SCN|MDL|MTL|MTK|GLK|OS|dispatch_)[A-Za-z0-9_]*$': 'type.system',
                '^(simd_[A-Za-z0-9_]+|vector_[A-Za-z0-9_]+|matrix_[A-Za-z0-9_]+|uint\\d+_t|int\\d+_t|size_t|uintptr_t)$': 'type.system',
                '^AAPL[A-Za-z0-9_]*$': 'type.project',
                '@default': 'identifier',
              },
            }],
            { include: '@whitespace' },
            [/[{}()\[\]]/, '@brackets'],
            [/0[xX][0-9a-fA-F]+[uUlL]*/, 'number.hex'],
            [/\d*\.\d+([eE][\-+]?\d+)?[fFlL]?/, 'number.float'],
            [/\d+[uUlL]*/, 'number'],
          ],
          whitespace: [
            [/[ \t\r\n]+/, 'white'],
            [/\/\*/, 'comment', '@comment'],
            [/\/\/.*$/, 'comment'],
          ],
          comment: [
            [/[^\/*]+/, 'comment'],
            [/\*\//, 'comment', '@pop'],
            [/[\/*]/, 'comment'],
          ],
        },
      });
    }

    // 3. Xcode .xcconfig
    if (!monaco.languages.getLanguages().some((l) => l.id === 'xcconfig')) {
      monaco.languages.register({ id: 'xcconfig', extensions: ['.xcconfig'] });
      monaco.languages.setMonarchTokensProvider('xcconfig', {
        tokenizer: {
          root: [
            [/\/\/.*$/, 'comment'],
            [/^\s*#include\??/, 'keyword.directive'],
            [/\$\([^)]+\)/, 'type.system'],
            [/^[A-Za-z0-9_]+(?=\s*[\[\=])/, 'type.project'],
            [/\[[^\]]+\]/, 'annotation'],
            [/"[^"]*"/, 'string'],
            [/\b(YES|NO)\b/, 'keyword'],
            [/\b\d+(\.\d+)*\b/, 'number'],
          ],
        },
      });
    }

    // 4. Xcode project.pbxproj (OpenStep plist)
    if (!monaco.languages.getLanguages().some((l) => l.id === 'pbxproj')) {
      monaco.languages.register({ id: 'pbxproj', extensions: ['.pbxproj'] });
      monaco.languages.setMonarchTokensProvider('pbxproj', {
        tokenizer: {
          root: [
            [/\/\/.*$/, 'comment'],
            [/\/\*/, 'comment', '@comment'],
            [/\b[0-9A-F]{24}\b/, 'number.hex'],
            [/"([^"\\]|\\.)*"/, 'string'],
            [/\b(isa|PBX[A-Za-z]+|XC[A-Za-z]+|YES|NO)\b/, 'keyword'],
            [/[A-Za-z_][A-Za-z0-9_]*(?=\s*=)/, 'type.project'],
            [/\b\d+\b/, 'number'],
          ],
          comment: [
            [/[^\/*]+/, 'comment'],
            [/\*\//, 'comment', '@pop'],
            [/[\/*]/, 'comment'],
          ],
        },
      });
    }

    // 5. Xcode 26.6 Default Dark Theme (calibrated 1:1 from Mac TigerVNC capture)
    monaco.editor.defineTheme('xcode-dark', {
      base: 'vs-dark',
      inherit: true,
      rules: [
        { token: '', foreground: 'DFDFE0', background: '1F1F24' },
        { token: 'comment', foreground: '6C7986' },
        { token: 'keyword', foreground: 'FC5FA3', fontStyle: 'bold' },
        { token: 'keyword.directive', foreground: 'FD8F3F', fontStyle: 'bold' },
        { token: 'string', foreground: 'FC6A5D' },
        { token: 'string.escape', foreground: 'FC6A5D', fontStyle: 'bold' },
        { token: 'number', foreground: 'D0BF69' },
        { token: 'number.float', foreground: 'D0BF69' },
        { token: 'number.hex', foreground: 'D0BF69' },
        { token: 'type', foreground: 'D0A8FF' },
        { token: 'type.identifier', foreground: 'FC5FA3', fontStyle: 'bold' },
        { token: 'type.system', foreground: 'D0A8FF' },
        { token: 'type.project', foreground: '67B7A4' },
        { token: 'support.function', foreground: 'A167E6' },
        { token: 'annotation', foreground: 'FD8F3F' },
        { token: 'identifier', foreground: 'DFDFE0' },
        { token: 'tag', foreground: 'FC5FA3' },
        { token: 'attribute.name', foreground: '67B7A4' },
        { token: 'attribute.value', foreground: 'FC6A5D' },
      ],
      colors: {
        'editor.background': '#1F1F24',
        'editor.foreground': '#DFDFE0',
        'editor.lineHighlightBackground': '#262830',
        'editor.lineHighlightBorder': '#00000000',
        'editor.selectionBackground': '#2E4E7E88',
        'editor.inactiveSelectionBackground': '#2E4E7E44',
        'editorLineNumber.foreground': '#5F6574',
        'editorLineNumber.activeForeground': '#C5CAD6',
        'editorGutter.background': '#1F1F24',
        'editorCursor.foreground': '#FFFFFF',
        'editorIndentGuide.background1': '#2A2C35',
        'editorIndentGuide.activeBackground1': '#3C404E',
        'editorWidget.background': '#24262E',
        'editorWidget.border': '#3A3E4A',
        'minimap.background': '#1F1F24',
        'minimapSlider.background': '#FFFFFF14',
        'minimapSlider.hoverBackground': '#FFFFFF26',
        'minimapSlider.activeBackground': '#FFFFFF36',
        'scrollbar.shadow': '#00000000',
        'scrollbarSlider.background': '#FFFFFF22',
        'scrollbarSlider.hoverBackground': '#FFFFFF44',
        'scrollbarSlider.activeBackground': '#FFFFFF66',
      },
    });

    // 6. Xcode 26.6 Default Light Theme
    monaco.editor.defineTheme('xcode-light', {
      base: 'vs',
      inherit: true,
      rules: [
        { token: '', foreground: '1D1D1F', background: 'FFFFFF' },
        { token: 'comment', foreground: '5D6C79' },
        { token: 'keyword', foreground: '9B2393', fontStyle: 'bold' },
        { token: 'keyword.directive', foreground: '643820', fontStyle: 'bold' },
        { token: 'string', foreground: 'C41A16' },
        { token: 'number', foreground: '1C00CF' },
        { token: 'number.float', foreground: '1C00CF' },
        { token: 'number.hex', foreground: '1C00CF' },
        { token: 'type.identifier', foreground: '9B2393', fontStyle: 'bold' },
        { token: 'type.system', foreground: '3900A0' },
        { token: 'type.project', foreground: '0F68A0' },
        { token: 'support.function', foreground: '326D74' },
        { token: 'annotation', foreground: '643820' },
      ],
      colors: {
        'editor.background': '#FFFFFF',
        'editor.foreground': '#1D1D1F',
        'editor.lineHighlightBackground': '#F3F6FA',
        'editor.lineHighlightBorder': '#00000000',
        'editorLineNumber.foreground': '#A0A6B2',
        'editorLineNumber.activeForeground': '#4A505E',
        'scrollbar.shadow': '#00000000',
        'scrollbarSlider.background': '#00000022',
        'scrollbarSlider.hoverBackground': '#00000044',
        'scrollbarSlider.activeBackground': '#00000060',
      },
    });
  }

  global.registerXcodeLanguagesAndThemes = registerXcodeLanguagesAndThemes;
})(window);
