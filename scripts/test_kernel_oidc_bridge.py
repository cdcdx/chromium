"""Artifact ABI checks: references, wrong visibility and partial groups fail."""
import struct
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import kernel_capability as gate


def class_fixture(methods, referenced=(), class_name='co/arupa/plugin/ArupaPluginBridge', class_flags=1):
    strings = list(dict.fromkeys([value for row in methods for value in row[:2]] + list(referenced) + [class_name]))
    pool = b''.join(b'\x01' + struct.pack('>H', len(s.encode())) + s.encode() for s in strings)
    indices = {s:i+1 for i,s in enumerate(strings)}
    pool += b'\x07' + struct.pack('>H', indices[class_name])
    header = struct.pack('>IHHH', 0xCAFEBABE, 0, 52, len(strings)+2)
    body = struct.pack('>HHHHH', class_flags, len(strings)+1, 0, 0, 0)  # class, interfaces, fields
    body += struct.pack('>H', len(methods))
    for name, descriptor, flags in methods:
        body += struct.pack('>HHHH', flags, indices[name], indices[descriptor], 0)
    return header + pool + body + b'\x00\x00'


class NavigationAbiTest(unittest.TestCase):
    def verify(self, entries, accepted, class_flags=0x0601):
        name = 'co/arupa/kernel/ChromiumWebView$Client'
        with tempfile.TemporaryDirectory() as directory:
            jar = io.BytesIO()
            with zipfile.ZipFile(jar, 'w') as archive:
                archive.writestr(name+'.class', class_fixture(entries, class_name=name, class_flags=class_flags))
            aar = Path(directory)/'navigation.aar'
            with zipfile.ZipFile(aar, 'w') as archive:archive.writestr('classes.jar',jar.getvalue())
            with patch.object(gate,'kernel_message_navigation_facts',return_value={'declared':True}):
                if accepted:self.assertTrue(gate.verify_aar_message_navigation(aar)['declared'])
                else:
                    with self.assertRaises(SystemExit):gate.verify_aar_message_navigation(aar)

    def entries(self, new_flags=1):
        return [('onOpenOpenerlessNavigation',gate.NAVIGATION_CALLBACKS_V1['legacy'],1),
                ('onOpenOpenerlessNavigation',gate.NAVIGATION_CALLBACKS_V1['context'],new_flags)]

    def test_old_and_new_default_callbacks_are_required(self):self.verify(self.entries(),True)
    def test_old_callback_alone_does_not_claim_context(self):self.verify(self.entries()[:1],False)
    def test_new_abstract_method_breaks_old_implementers(self):self.verify(self.entries(0x0401),False)
    def test_static_lookalike_is_not_a_callback(self):self.verify(self.entries(9),False)
    def test_private_callback_is_not_exported(self):self.verify(self.entries(2),False)
    def test_class_lookalike_is_not_client_interface(self):self.verify(self.entries(),False,class_flags=1)


class BridgeAbiTest(unittest.TestCase):
    def test_product_manifest_fingerprints_the_selected_host_checkout(self):
        source = next(p for p in gate.PRODUCT_CAPABILITY_CANDIDATES if p.is_file())
        with tempfile.TemporaryDirectory() as directory:
            selected = Path(directory) / source.name
            selected.write_bytes(source.read_bytes())
            overlay = Path(directory) / 'chrome/browser/arupa_android'
            overlay.parent.mkdir(parents=True)
            overlay.symlink_to(gate.WORKSPACE_ROOT / 'arupa_android', target_is_directory=True)
            with patch.object(gate, 'SRC', Path(directory)), \
                    patch.object(gate, 'PRODUCT_CAPABILITY_CANDIDATES', (selected,)):
                facts = gate.capability_manifest_data('test', 1, {}, {'major': 1, 'minor': 24})['android_product_contract']
            self.assertEqual(gate._sha256_file(selected), facts['source_sha256'])

    def test_constant_pool_reference_is_not_an_export(self):
        data = class_fixture([], gate.OIDC_GUEST_LOGIN_V1)
        self.assertEqual(set(), gate.class_public_static_methods(data))

    def test_public_static_exact_descriptors(self):
        entries = [(n, d, 9) for n,d in gate.OIDC_GUEST_LOGIN_V1.items()]
        self.assertEqual(set(gate.OIDC_GUEST_LOGIN_V1.items()),
                         gate.class_public_static_methods(class_fixture(entries)))

    def test_instance_or_private_method_is_not_an_export(self):
        entries = [('publicInstance', '()V', 1), ('privateStatic', '()V', 10)]
        self.assertEqual(set(), gate.class_public_static_methods(class_fixture(entries)))

    def test_corrupt_class_fails(self):
        for data in (b'', b'bad!', class_fixture([])[:-1]):
            with self.assertRaises(ValueError):
                gate.class_public_static_methods(data)

    def test_partial_source_feature_is_rejected(self):
        with patch.object(gate, '_read_source', return_value='public static String reserveOidcGuestLoginV1(int id, String login) {}'):
            with self.assertRaises(SystemExit):
                gate.kernel_oidc_guest_login_facts()

    def test_comments_do_not_declare_feature(self):
        source = '''/* public static String reserveOidcGuestLoginV1(int id, String login) {}
        public static boolean resumeOidcGuestLoginV1(String ticket, String login, String scope, String epoch) {}
        public static void cancelOidcGuestLoginV1(String ticket) {} */'''
        with patch.object(gate, '_read_source', return_value=source):
            self.assertFalse(gate.kernel_oidc_guest_login_facts()['declared'])

    def test_class_identity_and_visibility(self):
        for options in ({'class_name':'other/Bridge'}, {'class_flags':0}):
            with self.assertRaises(ValueError):
                gate.class_public_static_methods(class_fixture([], **options),
                    expected_class='co/arupa/plugin/ArupaPluginBridge')

    def test_archive_requires_complete_exact_method_abi(self):
        complete = [(n,d,9) for n,d in gate.OIDC_GUEST_LOGIN_V1.items()]
        wrong = [(n,'()V',9) for n,d in gate.OIDC_GUEST_LOGIN_V1.items()]
        with tempfile.TemporaryDirectory() as directory:
            for entries, accepted in [(complete,True),(complete[:-1],False),(wrong,False)]:
                jar = io.BytesIO()
                with zipfile.ZipFile(jar,'w') as archive:
                    archive.writestr('co/arupa/plugin/ArupaPluginBridge.class',class_fixture(entries))
                aar = Path(directory)/'test.aar'
                with zipfile.ZipFile(aar,'w') as archive:
                    archive.writestr('classes.jar',jar.getvalue())
                with patch.object(gate,'kernel_oidc_guest_login_facts',return_value={'declared':True}):
                    if accepted:
                        self.assertTrue(gate.verify_aar_oidc_guest_login(aar)['declared'])
                    else:
                        with self.assertRaises(SystemExit):
                            gate.verify_aar_oidc_guest_login(aar)

    def test_feature_source_signatures_are_atomic(self):
        source = '''public static String reserveOidcGuestLoginV1(int id, String login) {}
        public static boolean resumeOidcGuestLoginV1(String ticket, String login, String scope, String epoch) {}
        public static void cancelOidcGuestLoginV1(String ticket) {}'''
        with patch.object(gate, '_read_source', return_value=source):
            self.assertTrue(gate.kernel_oidc_guest_login_facts()['declared'])
        with patch.object(gate, '_read_source', return_value='class OldBridge {}'):
            self.assertFalse(gate.kernel_oidc_guest_login_facts()['declared'])

    def test_private_scope_needs_explicit_query_and_full_group(self):
        group = '''public static String reserveOidcGuestLoginV1(int id, String login) {}
        public static boolean resumeOidcGuestLoginV1(String a, String b, String c, String d) {}
        public static void cancelOidcGuestLoginV1(String ticket) {}'''
        query = 'public static int getOidcGuestLoginCapabilitiesV1() {}'
        with patch.object(gate, '_read_source', return_value=group):
            self.assertFalse(gate.kernel_oidc_guest_login_facts()['supported_scopes']['eligible_incognito'])
        with patch.object(gate, '_read_source', return_value=group + query):
            self.assertEqual({'getOidcGuestLoginCapabilitiesV1':'()I'}, gate.kernel_oidc_guest_login_facts()['capability_query'])
            self.assertTrue(gate.kernel_oidc_guest_login_facts()['supported_scopes']['eligible_incognito'])
        with patch.object(gate, '_read_source', return_value=query):
            with self.assertRaises(SystemExit):gate.kernel_oidc_guest_login_facts()


if __name__ == '__main__':
    unittest.main()
