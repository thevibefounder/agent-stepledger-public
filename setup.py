from setuptools import setup

setup(
    name='stepledger',
    version='0.1.0',
    description='Local checkpoint journal for project work',
    packages=['stepledger'],
    python_requires='>=3.9',
    entry_points={'console_scripts': ['stepledger=stepledger.__main__:main_cli']},
)
