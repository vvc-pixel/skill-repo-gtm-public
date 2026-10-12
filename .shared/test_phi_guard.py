#!/usr/bin/env python3
"""Guards the PHI guard. Run: python3 .shared/test_phi_guard.py"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from phi_guard import PHIFieldError, assert_safe_fields, pseudonym, redact, small_cell  # noqa: E402


class PhiGuardTest(unittest.TestCase):
    def test_blocks_patient_fields(self):
        for f in ["Name", "Account.PersonBirthdate", "Patient_DOB__c", "Contact.Email",
                  "HealthCloudGA__MedicalRecordNumber__c", "Description"]:
            with self.assertRaises(PHIFieldError, msg=f):
                assert_safe_fields(["Id", f])

    def test_allows_structural_fields(self):
        assert_safe_fields(["Id", "Status", "CreatedDate", "RecordType.Name", "Owner.Name"])

    def test_redacts_identifiers(self):
        out = redact("Pt John Smith DOB 03/04/1980 call 415-555-1212, MRN: 88812345, js@x.com")
        for leak in ["John", "Smith", "1980", "555-1212", "88812345", "js@x.com"]:
            self.assertNotIn(leak, out)

    def test_pseudonym_is_stable_and_hides_id(self):
        self.assertEqual(pseudonym("003xx0000001"), pseudonym("003xx0000001"))
        self.assertNotIn("003xx0000001", pseudonym("003xx0000001"))

    def test_small_cell_suppression(self):
        self.assertEqual(small_cell(3, threshold=5), "<5")
        self.assertEqual(small_cell(0, threshold=5), "0")
        self.assertEqual(small_cell(12, threshold=5), "12")


if __name__ == "__main__":
    unittest.main()
