#!/usr/bin/env perl
use strict;
use warnings;

my ($infile, $outfile) = @ARGV;
die "usage: $0 INFILE OUTFILE\n" unless defined $infile && defined $outfile;

open my $in, '<:raw', $infile or die "open($infile): $!";
local $/;
my $text = <$in>;
close $in;

my %font_prefix;
my $next_prefix = 0;

sub stable_prefix {
	my ($n) = @_;
	my @chars = ('A' .. 'Z');
	my $prefix = '';

	for (1 .. 6) {
		$prefix = $chars[$n % 26] . $prefix;
		$n = int($n / 26);
	}

	return $prefix;
}


# Subset prefixes are font-name metadata, not arbitrary tokens in streams or
# document text. Restrict normalization to the two PDF font-name dictionary
# entries that carry subset names.
$text =~ s{
	(/(?:BaseFont|FontName)\s+/)
	([A-Z]{6})\+
	([A-Za-z0-9\-]+?)
	(?:-(Identity-[HV]|UTF16))?
	(?=[\s/>])
}{
	my $entry = $1;
	my $source_prefix = $2;
	my $full = $3;
	my $suffix = defined($4) ? "-$4" : "";
	my $core = $full;
	$core =~ s/-(?:Identity-[HV]|UTF16)$//;

	my $font_key = "$source_prefix+$core";
	$font_prefix{$font_key} //= stable_prefix($next_prefix++);
	$entry . $font_prefix{$font_key} . '+' . $core . $suffix;
}gex;

# The trailer ID is outside all streams. Only normalize an /ID in the final
# trailer section, avoiding matching identical bytes inside compressed data.

my $trailer_start = rindex($text, "\ntrailer");
if ($trailer_start >= 0) {
	my $trailer = substr($text, $trailer_start + 1);
	$trailer =~ s{/ID\s+\[<[^>]+><[^>]+>\]}{/ID [<00000000000000000000000000000000><00000000000000000000000000000000>]}g;
	substr($text, $trailer_start + 1, length($text) - $trailer_start - 1, $trailer);
}

open my $out, '>:raw', $outfile or die "open($outfile): $!";
print {$out} $text;
close $out;
