"""Resolve extension class, method and field references in a Spring Boot JAR."""

import re
import struct
import subprocess
import tarfile
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager


class LinkageError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise LinkageError(reason)


@contextmanager
def package_jar(package, staging):
    with tempfile.TemporaryFile(dir=staging) as binary:
        with subprocess.Popen(['dpkg-deb', '--fsys-tarfile', str(package)],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            with tarfile.open(fileobj=process.stdout, mode='r|*') as filesystem:
                found = False
                for member in filesystem:
                    if member.name.removeprefix('./') != 'usr/share/thingsboard/bin/thingsboard.jar':
                        continue
                    require(member.isfile() and not found, 'invalid_package_application_jar')
                    with filesystem.extractfile(member) as source:
                        while block := source.read(1024 * 1024):
                            binary.write(block)
                    found = True
            require(process.wait() == 0 and found, 'package_application_jar_missing')
        binary.seek(0)
        with zipfile.ZipFile(binary) as jar:
            yield jar


def parse_class(binary):
    require(binary[:4] == b'\xca\xfe\xba\xbe', 'invalid_class_file')
    position = 8

    def read(shape):
        nonlocal position
        fields = struct.unpack_from('>' + shape, binary, position)
        position += struct.calcsize('>' + shape)
        return fields[0] if len(fields) == 1 else fields

    pool = [None] * read('H')
    index = 1
    while index < len(pool):
        tag = read('B')
        if tag == 1:
            size = read('H')
            pool[index] = (tag, binary[position:position + size])
            position += size
        else:
            shapes = {3: 'I', 4: 'I', 5: 'Q', 6: 'Q', 7: 'H', 8: 'H',
                      9: 'HH', 10: 'HH', 11: 'HH', 12: 'HH', 15: 'BH',
                      16: 'H', 17: 'HH', 18: 'HH', 19: 'H', 20: 'H'}
            require(tag in shapes, 'unsupported_constant_pool_entry')
            pool[index] = (tag, read(shapes[tag]))
        index += 2 if tag in (5, 6) else 1

    def text(index):
        return pool[index][1].decode('utf-8')

    def name(index):
        return text(pool[index][1]) if index else None

    flags, own, parent = read('HHH')
    parents = [name(parent)] + [name(read('H')) for _ in range(read('H'))]
    members = {}
    descriptors = set()
    for kind in ('field', 'method'):
        for _ in range(read('H')):
            access, key, descriptor = read('HHH')
            descriptor = text(descriptor)
            members[kind, text(key), descriptor] = access
            descriptors.add(descriptor)
            for _ in range(read('H')):
                read('H')
                length = read('I')
                position += length

    references, classes = set(), set()
    for entry in pool:
        if entry is None:
            continue
        tag, item = entry
        if tag == 7:
            classname = text(item)
            if classname.startswith('['):
                descriptors.add(classname)
            else:
                classes.add(classname)
        elif tag in (9, 10, 11):
            owner, signature = item
            key, descriptor = pool[signature][1]
            descriptor = text(descriptor)
            descriptors.add(descriptor)
            references.add((tag, name(owner), text(key), descriptor))
    for descriptor in descriptors:
        classes.update(re.findall(r'L([^;]+);', descriptor))
    return name(own), flags, parents, members, references, classes


class ApplicationClasses:
    def __init__(self, application, archives):
        self.classes = {}
        boot_classes = 'BOOT-INF/classes/'
        for entry in application.namelist():
            if entry.startswith(boot_classes) and entry.endswith('.class'):
                self.classes[entry[len(boot_classes):-6]] = (application, entry)
        manifest = application.read('META-INF/MANIFEST.MF')
        require(b'Main-Class: org.springframework.boot.loader.launch.PropertiesLauncher' in manifest,
                'application_extensions_launcher_missing')
        names = application.namelist()
        if 'BOOT-INF/classpath.idx' in names:
            order = re.findall(r'^- "(BOOT-INF/lib/[^"]+\.jar)"$',
                               application.read('BOOT-INF/classpath.idx').decode(), re.MULTILINE)
            require(set(order) == {name for name in names if name.startswith('BOOT-INF/lib/') and name.endswith('.jar')},
                    'invalid_application_jar_classpath')
        else:
            order = [name for name in names if name.startswith('BOOT-INF/lib/') and name.endswith('.jar')]
        for name in order:
            stream = archives.enter_context(application.open(name))
            library = archives.enter_context(zipfile.ZipFile(stream))
            for entry in library.namelist():
                if entry.endswith('.class') and not entry.startswith('META-INF/'):
                    self.classes.setdefault(entry[:-6], (library, entry))
        self.cache = {}

    def load(self, name):
        if name in self.classes and name not in self.cache:
            archive, entry = self.classes[name]
            self.cache[name] = parse_class(archive.read(entry))
        return self.cache.get(name)

    def resolve(self, tag, owner, key, descriptor, visited):
        if owner in visited:
            return None
        visited.add(owner)
        info = self.load(owner)
        if info is None:
            return None
        _, flags, parents, members, _, _ = info
        access = members.get(('field' if tag == 9 else 'method', key, descriptor))
        if access is not None:
            return access
        if key != '<init>':
            for parent in parents:
                access = self.resolve(tag, parent, key, descriptor, visited)
                if access is not None:
                    return access
        return None


def checked_types(extension):
    with zipfile.ZipFile(extension) as jar:
        return {entry[:-6]: parse_class(jar.read(entry)) for entry in jar.namelist()
                if entry.endswith('.class') and not entry.startswith('META-INF/')}


def verify(old_jar, new_jar, extensions):
    result = {}
    with ExitStack() as archives:
        old_app = ApplicationClasses(old_jar, archives)
        new_app = ApplicationClasses(new_jar, archives)
        for extension in extensions:
            classes = checked_types(extension)
            require(classes, 'extension_contains_no_classes')
            dependencies, references = set(), set()
            for _, _, _, _, member_refs, class_refs in classes.values():
                dependencies.update(name for name in class_refs if name not in classes)
                references.update(ref for ref in member_refs if ref[1] not in classes)
            checked_classes = set()
            for dependency in sorted(dependencies):
                old_class = old_app.load(dependency)
                if old_class is None and dependency.startswith(('java/', 'javax/', 'jdk/')):
                    continue
                new_class = new_app.load(dependency)
                require(old_class is not None and new_class is not None, 'extension_dependency_missing')
                class_flags = 0x0001 | 0x0010 | 0x0200 | 0x0400
                require((old_class[1] & class_flags) == (new_class[1] & class_flags),
                        'extension_dependency_access_changed')
                checked_classes.add(dependency)
            checked_references = 0
            for tag, owner, key, descriptor in sorted(references):
                if owner.startswith('[') or owner not in checked_classes:
                    continue
                old_access = old_app.resolve(tag, owner, key, descriptor, set())
                new_access = new_app.resolve(tag, owner, key, descriptor, set())
                # A member declared by an unchanged Java runtime class may be inherited.
                if old_access is None and new_access is None:
                    continue
                member_flags = 0x0001 | 0x0002 | 0x0004 | 0x0008
                require(old_access is not None and new_access is not None
                        and (old_access & member_flags) == (new_access & member_flags),
                        'extension_member_linkage_changed')
                checked_references += 1
            require(checked_classes and checked_references, 'extension_linkage_not_verified')
            result[extension.name] = {'extension_classes': len(classes), 'dependency_classes': len(checked_classes),
                                      'member_references': checked_references}
    return result
